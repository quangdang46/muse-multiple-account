import { useSyncExternalStore } from "react"
import type { Attachment } from "./attach"
import type { AutoApprovePolicy } from "./auto-approve"
import type {
  Account,
  Approval,
  Chat,
  ChatFile,
  ConnectionState,
  FeedUnit,
  Goal,
  Idea,
  LoginProfile,
  MailMessage,
  MailThread,
  Message,
  OrchChat,
  OrchDetail,
  OrchestratorBoard,
  Session,
  Task,
  TaskRun,
} from "./protocol"

export type View = "chat" | "feed" | "goals" | "ideas" | "tasks" | "mail" | "files" | "orchestrator"

/** The Orchestrator regions Tab cycles through; "chat" is the bottom panel. */
export type OrchRegion = "goals" | "workers" | "needs" | "chat"

/** A local-only chat line: an optimistic user bubble not yet echoed by the
 *  bridge, or a system note (/status output, slash confirmations). */
export type OrchLocalLine = {
  id: number
  role: "user" | "system"
  text: string
  at_ms: number
  /** Bridge baseline once the send landed; the echo retires the bubble. */
  baseline?: number | null
}

export const VIEWS: { id: View; label: string; icon: string; hint: string }[] = [
  { id: "chat", label: "Chat", icon: "▱", hint: "Talk with your Muse" },
  { id: "feed", label: "Feed", icon: "≡", hint: "Your daily editions" },
  { id: "goals", label: "Goals", icon: "◎", hint: "What you're working toward" },
  { id: "ideas", label: "Ideas", icon: "✦", hint: "Things your Muse can do" },
  { id: "tasks", label: "Tasks", icon: "◷", hint: "Reminders and recurring jobs" },
  { id: "mail", label: "Mail", icon: "@", hint: "Muse Mail inbox" },
  { id: "files", label: "Files", icon: "▤", hint: "Images and files in this chat" },
  { id: "orchestrator", label: "Orchestrator", icon: "⬡", hint: "Goals, workers and what needs you" },
]

// `off`: the account doesn't have this feature, so retrying won't help.
export type Loadable<T> = { status: "idle" | "loading" | "ready" | "error"; data?: T; error?: string; off?: boolean; at?: number }

export type Toast = {
  id: number; text: string; level: "info" | "success" | "error"; at: number
  /** Optional click target under the text (e.g. "Mở thư mục" after /export). */
  action?: { label: string; run: () => void }
}
export type DetailBody = string | { task: Task; runs: TaskRun[] }

/** Structured outcome of an account action, shown inside the overview. */
export type AccountNotice = { level: "ok" | "error"; text: string }

export type Overlay =
  | null
  | { kind: "palette"; query: string }
  | { kind: "help" }
  | { kind: "copy" }
  | { kind: "prompt"; title: string; placeholder: string; initial: string; action: "new_chat" | "rename" | "add_account" | "rename_account" | "orch_close_task" | "orch_send_instruction"; target?: string }
  | { kind: "confirm"; title: string; body: string; confirm: string; danger?: boolean; run: () => void;
      alt?: { label: string; run: () => void } }
  | { kind: "connect"; accountId: string; title: string; body: string }
  | { kind: "accounts"; index?: number; notice?: AccountNotice | null }
  | { kind: "detail"; title: string; subtitle?: string; body: DetailBody; loading?: boolean }
  | { kind: "quote" }
  | { kind: "approvals" }
  | { kind: "login" }

/** The /login browser-profile picker (overlay kind "login"). */
export type LoginPickerState = {
  status: "loading" | "ready" | "error" | "waiting" | "importing"
  profiles: LoginProfile[]
  index: number
  error?: string
  /** Profile key ("chrome:Profile 9") opened for sign-in, awaiting login. */
  waitingKey?: string | null
  /** Where Esc returns focus: the main composer or the orchestrator chat. */
  from: "chat" | "orchestrator"
}

export type BootPhase = "starting" | "connecting" | "auth" | "ready" | "fatal"

export type Pending = {
  key: string
  text: string
  at_ms: number
  failed?: boolean
  reply_to?: string | null
  attachments?: Attachment[]
  /** The account/chat this send belongs to; pending is global so a
   *  switch never carries a bubble into another transcript. */
  account_id?: string
  session_id?: string | null
  /** Highest message seq known when the send started. */
  after_seq?: number
  /** Bridge baseline once the send is confirmed; the echo/reply land after it. */
  baseline?: number
  /** Bridge confirmed the send; render as sent until the echo reconciles it. */
  sent?: boolean
}
export type DictationState = "idle" | "starting" | "recording" | "stopping"

/** A message the next send replies to; its preview text comes from `messages`. */
export type Quote = { id: string; role: "user" | "assistant" }

export type VoiceCallState = "idle" | "connecting" | "installing" | "active" | "ending"

export type State = {
  phase: BootPhase
  phaseDetail: string
  version: string
  /** Path of the running bridge, when it reports one; shown in the sidebar footer. */
  bridgePath: string
  demo: boolean
  accounts: Account[]
  activeAccountId: string
  /** Global auto-approve default, when the bridge sends one. */
  autoApproveGlobal: AutoApprovePolicy | null
  /** Approval keys ("account:id") already decided (auto or manual) this
   *  run, so a stale pending list / needs-you inbox item cannot
   *  resurrect the card. Pruned by the controller. */
  decidedApprovals: string[]
  /** An approvals refresh (backend re-checks auto-approve) is in flight. */
  approvalsRefreshing: boolean
  /** Unsent message-box text per account id, so drafts never cross accounts. */
  composerDrafts: Record<string, string>
  /** Images staged in the message box per account id, sent with the next message. */
  composerAttachments: Record<string, Attachment[]>
  connection: ConnectionState
  connectionDetail: string
  vmId: string
  identity: any
  chat: Chat
  sessions: Loadable<Session[]>
  messages: Message[]
  historyLoading: boolean
  draft: Message | null
  thinkingSince: number | null
  awaiting: boolean
  pending: Pending[]
  dictation: DictationState
  /** The latest non-final transcript while the user is speaking. */
  dictationPartial: string
  /** Final text waiting for the message box, which only exists in Chat. */
  dictationDraft: string | null
  /** The message the next send will quote, shown above the message box. */
  quote: Quote | null
  /** A voice call with Muse; the bridge owns the media session. */
  voiceCall: VoiceCallState
  view: View
  focus: "composer" | "sidebar" | "list"
  /** null shows the rail in wide chats only; Ctrl+B pins it open or shut. */
  sidebarOpen: boolean | null
  /** The full conversation picker, shown only while it has focus. */
  sidebarPeek: boolean
  sidebarIndex: number
  /** Account row selected in the sidebar (↑ past the first chat); null = chats. */
  sidebarAccountIndex: number | null
  overlay: Overlay
  toasts: Toast[]
  unread: number
  approvals: Approval[]
  feed: Loadable<FeedUnit[]>
  goals: Loadable<Goal[]>
  ideas: Loadable<Idea[]>
  tasks: Loadable<{ tasks: Task[]; runs: TaskRun[] }>
  mail: Loadable<{ mailbox: any; threads: MailThread[] }>
  mailThread: Loadable<MailMessage[]> & { id?: string }
  files: Loadable<ChatFile[]>
  /** Fleet board; global, not per account, so snapshots leave it alone. */
  orchestrator: Loadable<OrchestratorBoard>
  orchRegion: OrchRegion
  orchIndex: Record<OrchRegion, number>
  /** The orchestrator account's chat (transcript + activity + proposal). */
  orchChat: Loadable<OrchChat>
  /** Optimistic bubbles + local system lines, merged into the transcript. */
  orchChatLocal: OrchLocalLine[]
  /** Waiting for the orchestrator's reply to a send (baseline = seq watermark). */
  orchAwaiting: { baseline: number | null; since: number } | null
  /** Text to seed the chat composer with ("/" from a panel); nonce re-fires. */
  orchComposerSeed: { text: string; nonce: number } | null
  /** Account picker selection while no orchestrator account is set. */
  orchPickerIndex: number
  /** Open detail view (replaces the panels; chat stays at the bottom). */
  orchDetail: { kind: "goal" | "task" | "worker"; id: string } | null
  orchDetailData: Loadable<OrchDetail>
  /** Selected action/task row inside the detail view. */
  orchDetailIndex: number
  /** Inline detail form open (add task / edit budget); it owns the keys. */
  orchForm: { kind: "add_task" | "budget"; goal_id: string } | null
  /** Chat-centric layout toggles: goals rail collapsed to a strip,
   *  workers panel shown (hidden by default), all goals vs active only. */
  orchGoalsOpen: boolean
  orchWorkersOpen: boolean
  orchShowAllGoals: boolean
  /** Open Needs-You detail (replaces the chat transcript; Esc back). */
  orchNeedsDetail: { kind: "inbox" | "approval"; id: string; account_id?: string } | null
  /** Ask→Goal cards already answered/dismissed locally, by card key, so a
   *  poll that still carries them does not resurrect the card. */
  orchCardDone: Record<string, boolean>
  /** /login picker state; the overlay itself is overlay.kind === "login". */
  loginPicker: LoginPickerState | null
  /** Orchestrator composer has no text: digit keys answer question cards. */
  orchComposerEmpty: boolean
  selected: Record<View, number>
  syncBusy: boolean
}

// Below SIDEBAR_AUTO columns the chat list hides unless asked for; below SIDEBAR_MIN it never fits.
export const SIDEBAR_AUTO = 144
export const SIDEBAR_MIN = 60

export function sidebarVisible(s: Pick<State, "sidebarOpen" | "sidebarPeek" | "view">, width: number): boolean {
  if (width < SIDEBAR_MIN) return false
  return s.sidebarPeek || (s.sidebarOpen ?? (s.view === "chat" && width >= SIDEBAR_AUTO))
}

export function initialState(): State {
  return {
    phase: "starting",
    phaseDetail: "Starting up",
    version: "",
    bridgePath: "",
    demo: false,
    accounts: [],
    activeAccountId: "",
    autoApproveGlobal: null,
    decidedApprovals: [],
    approvalsRefreshing: false,
    composerDrafts: {},
    composerAttachments: {},
    connection: "connecting",
    connectionDetail: "",
    vmId: "",
    identity: null,
    chat: { session_id: null, title: "main chat" },
    sessions: { status: "idle" },
    messages: [],
    historyLoading: false,
    draft: null,
    thinkingSince: null,
    awaiting: false,
    pending: [],
    dictation: "idle",
    dictationPartial: "",
    dictationDraft: null,
    quote: null,
    voiceCall: "idle",
    view: "chat",
    focus: "composer",
    sidebarOpen: null,
    sidebarPeek: false,
    sidebarIndex: 0,
    sidebarAccountIndex: null,
    overlay: null,
    toasts: [],
    unread: 0,
    approvals: [],
    feed: { status: "idle" },
    goals: { status: "idle" },
    ideas: { status: "idle" },
    tasks: { status: "idle" },
    mail: { status: "idle" },
    mailThread: { status: "idle" },
    files: { status: "idle" },
    orchestrator: { status: "idle" },
    orchRegion: "goals",
    orchIndex: { goals: 0, workers: 0, needs: 0, chat: 0 },
    orchChat: { status: "idle" },
    orchChatLocal: [],
    orchAwaiting: null,
    orchComposerSeed: null,
    orchPickerIndex: 0,
    orchDetail: null,
    orchDetailData: { status: "idle" },
    orchDetailIndex: 0,
    orchForm: null,
    orchGoalsOpen: true,
    orchWorkersOpen: false,
    orchShowAllGoals: false,
    orchNeedsDetail: null,
    orchCardDone: {},
    loginPicker: null,
    orchComposerEmpty: true,
    selected: { chat: 0, feed: 0, goals: 0, ideas: 0, tasks: 0, mail: 0, files: 0, orchestrator: 0 },
    syncBusy: false,
  }
}

export class Store {
  private state: State
  private listeners = new Set<() => void>()

  constructor(state: State = initialState()) {
    this.state = state
  }

  get = (): State => this.state

  set = (patch: Partial<State> | ((s: State) => Partial<State>)) => {
    const next = typeof patch === "function" ? patch(this.state) : patch
    this.state = { ...this.state, ...next }
    for (const l of this.listeners) l()
  }

  subscribe = (l: () => void) => {
    this.listeners.add(l)
    return () => this.listeners.delete(l)
  }
}

export function useStore<T>(store: Store, select: (s: State) => T): T {
  return useSyncExternalStore(store.subscribe, () => select(store.get()))
}

export type OrderedMessage = { m: Message; at: number }

/** Transcript order is effective time, not seq: an assistant reply keeps
 *  the seq it started with but its at_ms is when it finalized, so a reply
 *  that finishes after the user already sent follow-ups belongs below
 *  them. Ties break by seq. A message with no usable at_ms inherits the
 *  nearest known time at or before it in seq order (the first known time
 *  when it leads the page, 0 when none is known), so it keeps its seq
 *  neighbourhood instead of jumping to the head of the transcript. The
 *  result depends only on the message set, so poll merges and reloads of
 *  the same history never flip the order. */
export function orderMessages(messages: Message[]): OrderedMessage[] {
  const bySeq = [...messages].sort((a, b) => a.seq - b.seq)
  const known = (m: Message) => (Number.isFinite(m.at_ms) && m.at_ms > 0 ? m.at_ms : 0)
  const firstKnown = bySeq.map(known).find((at) => at > 0) ?? 0
  let carry = firstKnown
  const ordered = bySeq.map((m) => {
    const at = known(m)
    if (at) carry = at
    return { m, at: at || carry }
  })
  return ordered.sort((a, b) => a.at - b.at || a.m.seq - b.m.seq)
}

// Insert or replace by seq, keep effective-time order (orderMessages). A
// widget that changes (a browser task finishing) comes back with a new seq
// but the same card id; keep the latest. A re-polled copy that lost its
// at_ms must not erase the known one and reshuffle the transcript.
export function mergeMessages(list: Message[], incoming: Message[]): Message[] {
  if (!incoming.length) return list
  const bySeq = new Map(list.map((m) => [m.seq, m]))
  for (const m of incoming) {
    const old = bySeq.get(m.seq)
    bySeq.set(m.seq, old && old.at_ms > 0 && !(m.at_ms > 0) ? { ...m, at_ms: old.at_ms } : m)
  }
  const sorted = orderMessages([...bySeq.values()]).map((x) => x.m)
  const latest = new Map<string, number>()
  for (const m of sorted) if (m.card?.id) latest.set(m.card.id, m.seq)
  return latest.size ? sorted.filter((m) => !m.card?.id || latest.get(m.card.id) === m.seq) : sorted
}

import { afterEach, describe, expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { App } from "../src/app"
import { Bridge } from "../src/bridge"
import { bar, orchHints, orchRows } from "../src/components/Orchestrator"
import { AppContext } from "../src/context"
import { Controller } from "../src/controller"
import type { Approval } from "../src/protocol"
import { orchSlashSuggestions } from "../src/slash-complete"
import { Store, initialState } from "../src/store"
import { createFakeTransport, type FakeOptions } from "./fake"

let setup: Awaited<ReturnType<typeof testRender>> | null = null

afterEach(() => {
  setup?.renderer.destroy()
  setup = null
})

async function mount(width = 120, height = 42, opts: FakeOptions = {}) {
  const store = new Store()
  const fake = createFakeTransport({ streamMs: 2, ...opts })
  const ctl = new Controller(new Bridge(fake), store)
  setup = await testRender(
    <AppContext.Provider value={{ ctl, store }}>
      <App />
    </AppContext.Provider>,
    { width, height, exitOnCtrlC: false },
  )
  ;(globalThis as any).IS_REACT_ACT_ENVIRONMENT = false
  await ctl.boot()
  const frame = async (pred: (f: string) => boolean, ms = 3000) => {
    const start = Date.now()
    let last = ""
    while (Date.now() - start < ms) {
      await setup!.renderOnce()
      last = setup!.captureCharFrame()
      if (pred(last)) return last
      await Bun.sleep(10)
    }
    throw new Error(`frame never matched:\n${last}`)
  }
  const open = async () => {
    setup!.mockInput.pressKey("o", { ctrl: true })
    return frame((x) => x.includes("Ship the release"))
  }
  const actions = () => fake.sent.filter((r) => r.method === "orchestrate_action").map((r) => r.params)
  return { store, ctl, fake, setup: setup!, frame, open, actions }
}

const approval = (overrides: Partial<Approval> = {}): Approval => ({
  id: "ap-orch", session_id: null, title: "Review this action",
  action: "Post the announcement", summary: "Muse wants to post it.",
  details: [], expires_at_ms: Date.now() + 5 * 60_000, revision: 1,
  options: [
    { kind: "allow_once", label: "Allow once" },
    { kind: "deny", label: "Deny" },
  ],
  ...overrides,
})

describe("Orchestrator tab", () => {
  test("renders chat-centric: active goals, drafting, needs-you codes, spec+question cards", async () => {
    const { fake, frame, open, setup: s, store } = await mount(120, 84)
    fake.setApprovals([approval()], "work")
    const f = await open()
    expect(store.get().view).toBe("orchestrator")
    expect(fake.sent.some((r) => r.method === "orchestrate_board")).toBe(true)
    expect(fake.sent.some((r) => r.method === "orchestrate_chat")).toBe(true)
    // Default: only pursuing + drafting goals; the rest are one f away.
    for (const text of ["GOALS 2", "@ship Ship the release", "pursuing", "nudges", "3/12",
      "rounds", "2/6", "Draft release notes", "@notes", "@wrk Work",
      "@docs Launch the new document", "✎ drafting", "Hiện tất cả (+3 ẩn)"])
      expect(f).toContain(text)
    expect(f).not.toContain("Clean the inbox")
    expect(f).not.toContain("WORKERS") // hidden by default
    // Needs-you: compact two-line items with @n codes + compact actions.
    for (const text of ["NEEDS YOU", "@n1", "@n2", "@n3", "[A]✓", "[D]✕",
      "Which label scheme", "Research went quiet", "[N]", "[R]✓", "pursuing", "needs you"])
      expect(f).toContain(text)
    expect(f).not.toContain("Venue booked")
    expect(f).toContain("Pause all")
    // Chat is the big center panel: transcript with mentions, proposal
    // + spec card (Duyệt/Sửa/Huỷ), question card, composer.
    const c = await frame((x) => x.includes("Proposed goal"))
    for (const text of ["CHAT · @per Personal", "How is the release going?", "On track: release notes",
      "· Sent to worker Work: Draft release notes", "@docs Launch the docs site",
      "Build and deploy the docs site → @wrk Work", "◆ Spec:", "SCOPE IN:", "SCOPE OUT:",
      "CRITERIA:", "ASSUMPTIONS · BẠN:", "ASSUMPTIONS · AI:", "OPEN QUESTIONS:",
      "Duyệt", "Sửa", "Huỷ", "Cần bạn chốt 2 câu", "★ khuyến nghị",
      "Message the orchestrator"])
      expect(c).toContain(text)
    // w toggles the workers panel (with auto-approve policy per row).
    s.mockInput.pressKey("w")
    const w = await frame((x) => x.includes("WORKERS"))
    expect(w).toContain("aa:all") // Work
    expect(w).toContain("aa:off") // Personal
    s.mockInput.pressKey("w")
    await frame((x) => !x.includes("▸ WORKERS"))
    // f shows every goal.
    s.mockInput.pressKey("f")
    const all = await frame((x) => x.includes("Clean the inbox"))
    expect(all).toContain("GOALS 5")
    expect(all).toContain("paused")
  })

  test("p pauses and resumes the selected goal; Shift+P is the kill switch", async () => {
    const { actions, fake, frame, open, setup: s } = await mount()
    await open()
    s.mockInput.pressKey("p") // pursuing goal -> pause_goal
    await frame((x) => x.includes("Paused “Ship the release”"))
    expect(actions()).toEqual([{ action: "pause_goal", goal_id: "og1" }])
    s.mockInput.pressKey("p") // paused goal -> resume_goal
    await frame((x) => x.includes("Resumed “Ship the release”"))
    expect(actions()).toEqual([
      { action: "pause_goal", goal_id: "og1" },
      { action: "resume_goal", goal_id: "og1" },
    ])
    s.mockInput.pressKey("P", { shift: true }) // kill switch
    await frame((x) => x.includes("PAUSED") && x.includes("Resume all"))
    expect(fake.sent.at(-1)).toMatchObject({ method: "orchestrate_action", params: { action: "pause_all" } })
  })

  test("w shows Workers, Enter opens worker detail, O opens that account's chat", async () => {
    const { frame, open, setup: s, store } = await mount(120, 64)
    await open()
    s.mockInput.pressKey("w") // workers hidden by default
    await frame((x) => x.includes("▸ WORKERS"))
    s.mockInput.pressArrow("down") // Personal -> Work
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("Worker: @wrk Work"))
    expect(f).toContain("Orchestrator ›")
    expect(f).toContain("[Esc] Back")
    expect(f).toContain("Draft release notes") // task Work is holding
    expect(store.get().orchDetail).toEqual({ kind: "worker", id: "work" })
    s.mockInput.pressKey("o")
    await frame((x) => x.includes("Message your Muse"))
    expect(store.get().view).toBe("chat")
    expect(store.get().activeAccountId).toBe("work")
    expect(store.get().focus).toBe("composer")
  })

  test("Needs-you: a approves, Enter opens detail, reply + nudge + resolve", async () => {
    const { actions, fake, frame, open, setup: s, store } = await mount(120, 64)
    fake.setApprovals([approval()], "work")
    await open()
    s.mockInput.pressTab() // goals -> needs (workers hidden)
    await frame((x) => x.includes("▸ NEEDS YOU"))
    s.mockInput.pressKey("a") // approval is first: allow_once on its account
    await frame((x) => x.includes("Approved") && !x.includes("[A]✓"))
    expect(fake.sent.filter((r) => r.method === "approval_decide").map((r) => r.params))
      .toEqual([{ account_id: "work", id: "ap-orch", decision: "allow_once", revision: 1 }])
    // Enter on the newest inbox item opens the full detail + reply box.
    s.mockInput.pressEnter()
    const d = await frame((x) => x.includes("@n3 NEEDS YOU"))
    expect(d).toContain("Không tự duyệt")
    expect(store.get().orchNeedsDetail).toEqual({ kind: "inbox", id: "oi4", account_id: "work" })
    s.mockInput.pressEscape()
    await frame((x) => x.includes("▸ NEEDS YOU") && !x.includes("@n3 NEEDS YOU"))
    s.mockInput.pressArrow("down") // @n1 label scheme
    s.mockInput.pressEnter()
    await frame((x) => x.includes("@n1 NEEDS YOU") && x.includes("1,240 threads"))
    await Bun.sleep(80)
    await s.mockInput.typeText("project-based")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Đã trả lời @n1"))
    expect(actions()).toContainEqual(
      { action: "reply_inbox", inbox_id: "oi1", code: "n1", text: "project-based" })
    s.mockInput.pressArrow("down") // @n2 idle Research
    s.mockInput.pressKey("r")
    await frame((x) => x.includes("Marked resolved") && !x.includes("Research went quiet"))
    expect(actions()).toContainEqual({ action: "resolve_inbox", inbox_id: "oi2" })
  })

  test("a bridge without the board shows an error, never crashes", async () => {
    const { frame, setup: s, store } = await mount(120, 42, { orchFails: true })
    s.mockInput.pressKey("o", { ctrl: true })
    const f = await frame((x) => x.includes("Couldn't load the board"))
    expect(f).toContain("GOALS")
    expect(f).toContain("NEEDS YOU")
    s.mockInput.pressKey("w") // workers still render from account state
    const w = await frame((x) => x.includes("WORKERS"))
    expect(w).toContain("Personal")
    expect(store.get().orchestrator.status).toBe("error")
    s.mockInput.pressKey("o", { ctrl: true }) // Ctrl+O again -> back to chat
    await frame((x) => x.includes("Message your Muse"))
    expect(store.get().view).toBe("chat")
  })

  test("narrow screens stack the regions, composer pinned, no overflow", async () => {
    const { open, store } = await mount(64, 42)
    const f = await open()
    expect(f).toContain("Orchestrator")
    expect(f).toContain("GOALS")
    expect(f).toContain("Ship the release")
    expect(f).toContain("Message the orchestrator") // sticky composer
    for (const line of f.split("\n")) expect([...line].length).toBeLessThanOrEqual(64)
    expect(store.get().view).toBe("orchestrator")
  })

  test("orchRows sorts needs-you and drops covered/resolved inbox items", () => {
    const s = initialState()
    s.approvals = [{ ...approval(), account_id: "work" }]
    s.orchestrator = {
      status: "ready",
      data: {
        paused: false, goals: [], tasks: [],
        inbox: [
          { id: "old", kind: "idle", text: "old", created_at: 1000, resolved_at: null },
          { id: "dup", kind: "approval", text: "dup", approval_id: "ap-orch", created_at: 3000, resolved_at: null },
          { id: "new", kind: "ask_user", text: "new", created_at: 2000, resolved_at: null },
          { id: "done", kind: "idle", text: "done", created_at: 4000, resolved_at: 5000 },
        ],
      },
    }
    expect(orchRows(s).needs.map((r) => r.kind === "approval" ? r.approval.id : r.kind === "inbox" ? r.item.id : ""))
      .toEqual(["ap-orch", "new", "old"])
    expect(orchRows(s).chat).toEqual([])
  })
})

describe("Orchestrator chat", () => {
  test("i focuses the composer, Enter sends, reply lands, Esc back to panels", async () => {
    const { fake, frame, open, setup: s, store } = await mount(120, 64)
    await open()
    s.mockInput.pressKey("i")
    await frame((x) => x.includes("▸ CHAT"))
    expect(store.get().orchRegion).toBe("chat")
    expect(store.get().focus).toBe("composer")
    await s.mockInput.typeText("Status please, team")
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("Got it — noted"))
    expect(f).toContain("Status please, team") // user bubble / echo
    expect(fake.sent.filter((r) => r.method === "orchestrate_chat_send").map((r) => r.params))
      .toEqual([{ text: "Status please, team" }])
    expect(store.get().orchAwaiting).toBeNull()
    await Bun.sleep(120)
    s.mockInput.pressEscape() // empty box: dismisses the proposal first
    await frame((x) => !x.includes("Proposed goal"))
    await Bun.sleep(120)
    s.mockInput.pressEscape() // now leaves to the panels
    await frame((x) => x.includes("▸ GOALS"))
    expect(store.get().orchRegion).toBe("goals")
    expect(store.get().focus).toBe("list")
    // Tab cycles goals -> needs -> chat (workers hidden by default).
    s.mockInput.pressTab()
    await frame((x) => x.includes("▸ NEEDS YOU"))
    s.mockInput.pressTab()
    await frame((x) => x.includes("▸ CHAT"))
    expect(store.get().focus).toBe("composer")
    await Bun.sleep(200)
    s.mockInput.pressTab() // menu closed: Tab cycles on to goals
    await frame((x) => x.includes("▸ GOALS"))
  })

  test("/ from a panel seeds the composer; /status answers locally", async () => {
    const { fake, frame, open, setup: s } = await mount(120, 64)
    await open()
    s.mockInput.pressKey("/")
    const menu = await frame((x) => x.includes("/goal") && x.includes("Board summary"))
    expect(menu).toContain("/pause")
    await Bun.sleep(80) // seed lands in the textarea
    await s.mockInput.typeText("status")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("Status —"))
    expect(f).toContain("pursuing")
    expect(f).toContain("Ship the release (pursuing")
    // Local only: nothing was sent to the orchestrator chat.
    expect(fake.sent.some((r) => r.method === "orchestrate_chat_send")).toBe(false)
  })

  test("slash autocomplete fills /status; /pause and /resume hit the kill switch", async () => {
    const { actions, frame, open, setup: s } = await mount(120, 64)
    await open()
    s.mockInput.pressKey("i")
    await frame((x) => x.includes("▸ CHAT"))
    await s.mockInput.typeText("/st")
    await frame((x) => x.includes("/status") && x.includes("↑↓ choose"))
    s.mockInput.pressTab() // fill
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Status —"))
    await s.mockInput.typeText("/pause")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Orchestration paused (kill switch on)") && x.includes("PAUSED"))
    await s.mockInput.typeText("/resume")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Orchestration resumed."))
    expect(actions()).toEqual([{ action: "pause_all" }, { action: "resume_all" }])
  })

  test("/goal asks for a proposal and the card appears", async () => {
    const { fake, frame, open, setup: s } = await mount(120, 64)
    await open()
    s.mockInput.pressKey("i")
    await frame((x) => x.includes("▸ CHAT"))
    await s.mockInput.typeText("/goal Write the changelog")
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("Write the changelog") && x.includes("Duyệt"))
    expect(f).toContain("◆ Spec:")
    expect(fake.sent.filter((r) => r.method === "orchestrate_chat_send").map((r) => r.params))
      .toEqual([{ text: "Propose a goal: Write the changelog" }])
  })

  test("Enter on an empty composer creates the proposed goal on the board", async () => {
    const { actions, frame, open, setup: s, store } = await mount(120, 84)
    await open()
    s.mockInput.pressKey("i")
    await frame((x) => x.includes("▸ CHAT"))
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("Goal created") && !x.includes("Proposed goal"))
    expect(actions()[0]).toMatchObject({ action: "create_goal_proposal" })
    expect(actions()[0].proposal.hash).toBe("prop-1")
    expect(store.get().orchestrator.data?.goals.some((g) => g.title === "Launch the docs site")).toBe(true)
    expect(store.get().orchestrator.data?.tasks.some((t) => t.title === "Build and deploy the docs site")).toBe(true)
    expect(f).toContain("Launch the docs site") // now a goal card (or its activity line)
  })

  test("Esc on an empty composer dismisses the proposal, Esc again leaves", async () => {
    const { actions, frame, open, setup: s, store } = await mount(120, 64)
    await open()
    s.mockInput.pressKey("i")
    await frame((x) => x.includes("▸ CHAT"))
    s.mockInput.pressEscape()
    await frame((x) => !x.includes("Proposed goal"))
    expect(actions()).toEqual([{ action: "dismiss_proposal", hash: "prop-1" }])
    expect(store.get().orchRegion).toBe("chat") // still in the composer
    s.mockInput.pressEscape()
    await frame((x) => x.includes("▸ GOALS"))
    expect(store.get().focus).toBe("list")
  })

  test("no orchestrator account: picker sets one and enables the composer", async () => {
    const { actions, frame, setup: s, store } = await mount(120, 64, { orchNoAccount: true })
    s.mockInput.pressKey("o", { ctrl: true })
    const f = await frame((x) => x.includes("No orchestrator account yet"))
    expect(f).toContain("Make orchestrator")
    expect(f).toContain("Pick an orchestrator account above")
    // Tab goals -> needs -> chat (the picker).
    s.mockInput.pressTab(); s.mockInput.pressTab()
    await frame((x) => x.includes("▸ CHAT") && x.includes("[↵] Make orchestrator"))
    // The composer takes focus even before an orchestrator is picked
    // (so @mentions work); ↑↓ + Enter on the empty box drives the picker.
    expect(store.get().focus).toBe("composer")
    s.mockInput.pressArrow("down") // Personal -> Work
    s.mockInput.pressEnter()
    const g = await frame((x) => x.includes("I am your orchestrator now"))
    expect(actions()).toEqual([{ action: "set_orchestrator", account_id: "work" }])
    expect(store.get().orchestrator.data?.orchestrator_account).toBe("work")
    expect(store.get().focus).toBe("composer")
    expect(g).toContain("CHAT · @wrk Work")
    expect(g).toContain("Message the orchestrator")
  })
})

describe("Orchestrator detail views", () => {
  test("goal detail opens, Esc backs out keeping the selection", async () => {
    const { frame, open, setup: s, store } = await mount(120, 64)
    await open()
    s.mockInput.pressKey("f") // paused goals are hidden by default
    await frame((x) => x.includes("GOALS 5"))
    for (let i = 0; i < 5; i++) s.mockInput.pressArrow("down") // -> Clean the inbox
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("Goal: @clean Clean the inbox") && x.includes("HISTORY"))
    for (const text of ["Orchestrator ›", "[Esc] Back", "Zero unread", "done when: Inbox empty",
      "BUDGET", "nudges", "1/5", "TASKS", "Archive old threads",
      "[A] Add task", "[B] Edit budget", "[X] Close goal", "HISTORY"])
      expect(f).toContain(text)
    // Chat is still there under the detail.
    expect(f).toContain("Message the orchestrator")
    s.mockInput.pressEscape()
    await frame((x) => x.includes("▸ GOALS") && !x.includes("HISTORY"))
    expect(store.get().orchDetail).toBeNull()
    expect(store.get().orchRegion).toBe("goals")
    expect(store.get().orchIndex.goals).toBe(5)
  })

  test("task detail shows the latest reply; O opens the exact worker session", async () => {
    const { frame, open, setup: s, store } = await mount(120, 64)
    await open()
    s.mockInput.pressArrow("down") // Draft release notes (Work, s-sprint)
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("Task: @notes Draft release notes") && x.includes("Draft is about 80%"))
    for (const text of ["worker @wrk Work", "session s-sprint", "LATEST WORKER REPLY",
      "Draft is about 80% done", "[O] Open worker chat", "[N] Nudge",
      "[G] Send instruction", "[E] Close with evidence", "HISTORY"])
      expect(f).toContain(text)
    s.mockInput.pressKey("o")
    await frame((x) => x.includes("Sprint board"))
    expect(store.get().view).toBe("chat")
    expect(store.get().activeAccountId).toBe("work")
    expect(store.get().chat.session_id).toBe("s-sprint")
    expect(store.get().focus).toBe("composer")
  })

  test("task detail: G sends an instruction, E closes with evidence", async () => {
    const { actions, frame, open, setup: s } = await mount(120, 64)
    await open()
    s.mockInput.pressArrow("down")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Task: @notes Draft release notes") && x.includes("Draft is about 80%"))
    s.mockInput.pressKey("g")
    await frame((x) => x.includes("Send instruction to worker"))
    await Bun.sleep(80)
    await s.mockInput.typeText("Focus on the highlights")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Instruction sent to worker"))
    expect(actions()).toContainEqual(
      { action: "nudge_task", task_id: "ot1", text: "Focus on the highlights" })
    s.mockInput.pressKey("e")
    await frame((x) => x.includes("Close task with evidence"))
    await Bun.sleep(80)
    await s.mockInput.typeText("Notes published at example.com")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Task closed with evidence"))
    expect(actions()).toContainEqual(
      { action: "close_task", task_id: "ot1", evidence: "Notes published at example.com" })
  })

  test("add task form: title, worker and existing session", async () => {
    const { actions, frame, open, setup: s } = await mount(120, 64)
    await open()
    s.mockInput.pressEnter() // Ship the release detail
    await frame((x) => x.includes("Goal: @ship Ship the release") && x.includes("HISTORY"))
    s.mockInput.pressKey("a")
    await frame((x) => x.includes("Add task") && x.includes("New chat"))
    await s.mockInput.typeText("Write the changelog")
    s.mockInput.pressTab() // worker field (defaults to Work)
    await frame((x) => x.includes("▸ Worker"))
    s.mockInput.pressTab() // session field
    await frame((x) => x.includes("▸ Session"))
    s.mockInput.pressArrow("right") // New chat -> Sprint board
    await frame((x) => x.includes("Sprint board"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Task added for Work"))
    expect(actions()).toContainEqual({
      action: "add_task", goal_id: "og1", account_id: "work",
      title: "Write the changelog", session_id: "s-sprint",
    })
    await frame((x) => x.includes("Write the changelog") && !x.includes("[↵] Create task"))
  })

  test("budget form edits limits and saves", async () => {
    const { actions, frame, open, setup: s, store } = await mount(120, 64)
    await open()
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Goal: @ship Ship the release") && x.includes("HISTORY"))
    s.mockInput.pressKey("b")
    await frame((x) => x.includes("Edit budget") && x.includes("Max nudges"))
    await Bun.sleep(80) // input focus lands
    // First field is max nudges (12): clear it and type 20.
    s.mockInput.pressBackspace()
    await Bun.sleep(40)
    s.mockInput.pressBackspace()
    await Bun.sleep(40)
    await s.mockInput.typeText("20")
    await Bun.sleep(40)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Budget updated"))
    expect(actions()).toContainEqual({
      action: "update_goal_budget", goal_id: "og1",
      budget: { max_nudges: 20, max_rounds: 6, max_minutes: 240, quota_percent: 80 },
    })
    expect(store.get().orchForm).toBeNull()
    await frame((x) => x.includes("3/20"))
  })

  test("close goal confirm offers achieved and unmet", async () => {
    const { actions, frame, open, setup: s, store } = await mount(120, 64)
    await open()
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Goal: @ship Ship the release"))
    s.mockInput.pressKey("x")
    const f = await frame((x) => x.includes("Close this goal?"))
    expect(f).toContain("Mark achieved")
    expect(f).toContain("Mark unmet")
    s.mockInput.pressKey("p") // the alt choice: unmet
    await frame((x) => x.includes("Goal closed as unmet"))
    expect(actions()).toContainEqual(
      { action: "close_goal", goal_id: "og1", status: "unmet" })
    expect(store.get().orchestrator.data?.goals.find((g) => g.id === "og1")?.status).toBe("unmet")
  })
})

describe("orchestrator helpers", () => {
  test("bar renders filled and empty cells", () => {
    expect(bar(0, 4, 8)).toBe("░░░░░░░░")
    expect(bar(2, 4, 8)).toBe("████░░░░")
    expect(bar(9, 4, 8)).toBe("████████")
    expect(bar(1, 0, 4)).toBe("░░░░")
  })

  test("hints follow region, detail and chat", () => {
    const s = initialState()
    s.accounts = [{ id: "work", label: "Work" } as any]
    s.approvals = [{ ...approval(), account_id: "work" }]
    s.orchestrator = { status: "ready", data: { paused: false, goals: [], tasks: [], inbox: [] } }
    s.orchRegion = "needs"
    expect(orchHints(s).map(([k]) => k)).toEqual(["↵", "a", "d", "i", "Tab", "P"])
    s.orchRegion = "workers"
    expect(orchHints(s)[0]).toEqual(["↵", "Details"])
    s.orchRegion = "goals"
    expect(orchHints(s).map(([k]) => k)).toEqual(["i", "Tab", "P"])
    s.orchRegion = "chat"
    expect(orchHints(s).map(([k]) => k)).toEqual(["↑↓", "↵", "Tab"]) // picker: no orchestrator
    s.orchestrator.data!.orchestrator_account = "work"
    expect(orchHints(s)).toEqual([["↵", "Send"], ["@", "Mention"], ["/", "Commands"], ["Esc", "Panels"]])
    s.orchDetail = { kind: "goal", id: "og1" }
    expect(orchHints(s).map(([k]) => k)).toEqual(["↵", "P", "A", "B", "X", "Esc"])
    s.orchDetail = { kind: "task", id: "ot1" }
    expect(orchHints(s).map(([k]) => k)).toEqual(["O", "N", "G", "E", "Esc"])
  })

  test("orch slash suggestions", () => {
    expect(orchSlashSuggestions("/").map((x) => x.label))
      .toEqual(["/goal", "/status", "/login", "/alias", "/export", "/pause", "/resume"])
    expect(orchSlashSuggestions("/st").map((x) => x.insert)).toEqual(["/status"])
    expect(orchSlashSuggestions("/goal ")[0]).toBeUndefined() // free-text argument
    expect(orchSlashSuggestions("hello")).toEqual([])
    const goal = orchSlashSuggestions("/go")[0]!
    expect(goal.insert).toBe("/goal ")
    expect(goal.submit).toBe(false)
    expect(orchSlashSuggestions("/pause")[0]!.submit).toBe(true)
  })
})

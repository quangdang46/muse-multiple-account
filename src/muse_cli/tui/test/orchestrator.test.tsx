import { afterEach, describe, expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { App } from "../src/app"
import { Bridge } from "../src/bridge"
import { orchRows } from "../src/components/Orchestrator"
import { AppContext } from "../src/context"
import { Controller } from "../src/controller"
import type { Approval } from "../src/protocol"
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
  return { store, ctl, fake, setup: setup!, frame, open }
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
  test("renders goals, workers and needs-you with every status", async () => {
    const { fake, frame, open, store } = await mount()
    fake.setApprovals([approval()], "work")
    const f = await open()
    expect(store.get().view).toBe("orchestrator")
    expect(fake.sent.some((r) => r.method === "orchestrate_board")).toBe(true)
    // Goals + tasks, all statuses from the seed board.
    for (const text of ["Goals", "Ship the release", "pursuing", "nudges 3/12", "rounds 2/6",
      "Draft release notes", "waiting approval", "Tag the build",
      "Clean the inbox", "paused", "Archive old threads", "blocked",
      "Book the venue", "achieved", "Signed copy in Drive",
      "Research competitors", "budget limited", "Scrape pricing pages", "failed"])
      expect(f).toContain(text)
    // Workers with live status + usage.
    for (const text of ["Workers", "Personal", "Work", "28%"]) expect(f).toContain(text)
    // Needs-you: the pending approval and the unresolved inbox items,
    // but not the resolved one.
    for (const text of ["Needs you", "Post the announcement", "Approve", "Deny",
      "Which label scheme", "Research went quiet", "Nudge", "Resolved"])
      expect(f).toContain(text)
    expect(f).not.toContain("Venue booked")
    expect(f).toContain("Pause all")
    await frame((x) => x.includes("Research"))
  })

  test("Enter pauses and resumes the selected goal through the bridge", async () => {
    const { fake, frame, open, setup: s } = await mount()
    await open()
    s.mockInput.pressEnter() // pursuing goal -> pause_goal
    await frame((x) => x.includes("Paused “Ship the release”"))
    expect(fake.sent.filter((r) => r.method === "orchestrate_action").map((r) => r.params))
      .toEqual([{ action: "pause_goal", goal_id: "og1" }])
    s.mockInput.pressKey("p") // paused goal -> resume_goal
    await frame((x) => x.includes("Resumed “Ship the release”"))
    expect(fake.sent.filter((r) => r.method === "orchestrate_action").map((r) => r.params))
      .toEqual([
        { action: "pause_goal", goal_id: "og1" },
        { action: "resume_goal", goal_id: "og1" },
      ])
    s.mockInput.pressKey("P", { shift: true }) // kill switch
    await frame((x) => x.includes("⏸ paused") && x.includes("Resume all"))
    expect(fake.sent.at(-1)).toMatchObject({ method: "orchestrate_action", params: { action: "pause_all" } })
  })

  test("Tab to Workers, Enter opens that account's chat", async () => {
    const { frame, open, setup: s, store } = await mount()
    await open()
    s.mockInput.pressTab()
    await frame((x) => x.includes("▸ Workers"))
    s.mockInput.pressArrow("down") // Personal -> Work
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Message your Muse"))
    expect(store.get().view).toBe("chat")
    expect(store.get().activeAccountId).toBe("work")
    expect(store.get().focus).toBe("composer")
  })

  test("Needs-you: a approves, Enter nudges, x resolves", async () => {
    const { fake, frame, open, setup: s } = await mount()
    fake.setApprovals([approval()], "work")
    await open()
    s.mockInput.pressTab()
    s.mockInput.pressTab()
    await frame((x) => x.includes("▸ Needs you"))
    s.mockInput.pressKey("a") // approval is first: allow_once on its account
    await frame((x) => x.includes("Approved") && !x.includes("Approve   Deny"))
    expect(fake.sent.filter((r) => r.method === "approval_decide").map((r) => r.params))
      .toEqual([{ account_id: "work", id: "ap-orch", decision: "allow_once", revision: 1 }])
    s.mockInput.pressEnter() // newest inbox item -> nudge its task
    await frame((x) => x.includes("Nudged"))
    expect(fake.sent.filter((r) => r.method === "orchestrate_action").map((r) => r.params))
      .toEqual([{ action: "nudge_task", task_id: "ot4" }])
    s.mockInput.pressArrow("down")
    s.mockInput.pressKey("x") // older inbox item -> resolve
    await frame((x) => x.includes("Marked resolved") && !x.includes("Research went quiet"))
    expect(fake.sent.filter((r) => r.method === "orchestrate_action").map((r) => r.params))
      .toEqual([
        { action: "nudge_task", task_id: "ot4" },
        { action: "resolve_inbox", inbox_id: "oi2" },
      ])
  })

  test("a bridge without the board shows an error, never crashes", async () => {
    const { frame, setup: s, store } = await mount(120, 42, { orchFails: true })
    s.mockInput.pressKey("o", { ctrl: true })
    const f = await frame((x) => x.includes("Couldn't load the board"))
    expect(f).toContain("Workers") // accounts still render from state
    expect(f).toContain("Personal")
    expect(store.get().orchestrator.status).toBe("error")
    s.mockInput.pressKey("o", { ctrl: true }) // Ctrl+O again -> back to chat
    await frame((x) => x.includes("Message your Muse"))
    expect(store.get().view).toBe("chat")
  })

  test("narrow screens stack the regions without overflowing", async () => {
    const { open, store } = await mount(64, 42)
    const f = await open()
    expect(f).toContain("Orchestrator")
    expect(f).toContain("Goals")
    expect(f).toContain("Ship the release")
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
  })
})

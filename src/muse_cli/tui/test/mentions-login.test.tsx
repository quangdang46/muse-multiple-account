import { afterEach, describe, expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { App } from "../src/app"
import { Bridge } from "../src/bridge"
import { AppContext } from "../src/context"
import { Controller } from "../src/controller"
import {
  aliasBase, applyMention, loginProfileView, mentionSegments, mentionToken,
  needsCodes, parseAliasArg, parseGoalArg, parseNeedsReply, questionViews, specView,
} from "../src/mentions"
import { Store } from "../src/store"
import { createFakeTransport, type FakeOptions } from "./fake"

let setup: Awaited<ReturnType<typeof testRender>> | null = null
afterEach(() => { setup?.renderer.destroy(); setup = null })

async function mount(width = 160, height = 50, opts: FakeOptions = {}) {
  const store = new Store()
  const fake = createFakeTransport({ streamMs: 2, ...opts })
  const ctl = new Controller(new Bridge(fake), store)
  setup = await testRender(
    <AppContext.Provider value={{ ctl, store }}><App /></AppContext.Provider>,
    { width, height, exitOnCtrlC: false },
  )
  ;(globalThis as any).IS_REACT_ACT_ENVIRONMENT = false
  await ctl.boot()
  const frame = async (pred: (f: string) => boolean, ms = 4000) => {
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
  const openOrch = async () => {
    setup!.mockInput.pressKey("o", { ctrl: true })
    return frame((x) => x.includes("Ship the release"))
  }
  const clickText = async (f: string, text: string) => {
    const lines = f.split("\n")
    const y = lines.findIndex((l) => l.includes(text))
    expect(y).toBeGreaterThanOrEqual(0)
    await setup!.mockMouse.click(lines[y]!.indexOf(text) + 1, y)
  }
  const actions = () => fake.sent.filter((r) => r.method === "orchestrate_action").map((r) => r.params)
  const chatSends = () => fake.sent.filter((r) => r.method === "orchestrate_chat_send").map((r) => r.params.text)
  return { store, ctl, fake, setup: setup!, frame, openOrch, clickText, actions, chatSends }
}

describe("mentions helpers", () => {
  test("alias derivation, needs codes never collide, parsers", () => {
    expect(aliasBase("Ship Q3 report")).toBe("sqr")
    expect(aliasBase("Work")).toBe("work")
    const codes = needsCodes(
      [{ id: "a1" } as any],
      [{ id: "i1", code: "n1" } as any, { id: "i2" } as any],
    )
    expect(codes.get("i1")).toBe("n1")
    expect(new Set(codes.values()).size).toBe(3)
    expect(codes.get("a1")).not.toBe("n1")
    expect(parseNeedsReply("@n1 project-based")).toEqual({ code: "n1", body: "project-based" })
    expect(parseNeedsReply("@wrk hi")).toBeNull()
    expect(parseGoalArg("--fast @wrk Ship it")).toEqual({ fast: true, aliases: ["wrk"], text: "@wrk Ship it" })
    expect(parseAliasArg("@wrk work2")).toEqual({ from: "wrk", to: "work2" })
    const segs = mentionSegments("ping @wrk and @unknown", new Set(["wrk"]))
    expect(segs.filter((s) => s.mention).map((s) => s.mention)).toEqual(["wrk"])
  })

  test("spec/question/login normalization is defensive", () => {
    const spec = specView({
      objective: "O", scope_in: ["a"], acceptance_criteria: ["c"],
      assumptions: [{ text: "mine", source: "user" }, { text: "ai guess", source: "ai_proposed" }, "plain"],
      status: "ready", fast: true,
    } as any)!
    expect(spec.scopeIn).toEqual(["a"])
    expect(spec.assumptionsUser).toContain("mine")
    expect(spec.assumptionsAi).toContain("ai guess")
    expect(spec.fast).toBe(true)
    const qs = questionViews(Array.from({ length: 6 }, (_, i) => ({
      question: `Q${i}`, options: [{ label: "yes", recommended: true }, "no"],
    })) as any)
    expect(qs.length).toBe(4)
    expect(qs[0]!.options[0]!.recommended).toBe(true)
    const p = loginProfileView({ browser: "chrome", name: "P7", signed_in: true, account_alias: "res" } as any)
    expect(p.loggedIn).toBe(true)
    expect(p.accountAlias).toBe("res")
  })
})

describe("mention token positions", () => {
  test("@ triggers at start, after space/punct, mid-text at cursor", () => {
    expect(mentionToken("@")).toEqual({ query: "", start: 0, end: 1 })
    expect(mentionToken("hi @wr")).toEqual({ query: "wr", start: 3, end: 6 })
    expect(mentionToken("/goal @")).toEqual({ query: "", start: 6, end: 7 })
    expect(mentionToken("(@wr) tail", 4)).toEqual({ query: "wr", start: 1, end: 4 })
    expect(mentionToken("mail a@b")).toBeNull()
    expect(mentionToken("done @wrk ")).toBeNull()
    const token = mentionToken("ping @wr please", 8)!
    expect(applyMention("ping @wr please", token, "wrk"))
      .toEqual({ text: "ping @wrk please", cursor: 9 })
    expect(applyMention("@", mentionToken("@")!, "wrk"))
      .toEqual({ text: "@wrk ", cursor: 5 })
  })
})

describe("orchestrator mentions + alias + needs reply", () => {
  test("@ from a panel seeds the composer and opens suggestions", async () => {
    const { frame, openOrch, setup: s } = await mount()
    await openOrch()
    await s.mockInput.typeText("@")
    const menu = await frame((x) => x.includes("@wrk") && x.includes("Work"))
    expect(menu).toContain("choose")
    s.mockInput.pressEscape()
    await frame((x) => !x.includes("Tab/Enter/click tag"))
  })

  test("bare @ in the composer lists accounts/goals/tasks/needs", async () => {
    const { frame, openOrch, setup: s } = await mount()
    await openOrch()
    s.mockInput.pressKey("i")
    await frame((x) => x.includes("▸ CHAT"))
    await s.mockInput.typeText("@")
    const menu = await frame((x) => x.includes("@n1") && x.includes("@per"))
    expect(menu).toContain("Personal")
  })

  test("@ works before an orchestrator is picked (board empty)", async () => {
    const { frame, openOrch, setup: s } = await mount(160, 50, { orchNoAccount: true })
    await openOrch()
    await s.mockInput.typeText("@")
    const menu = await frame((x) => x.includes("@wrk") && x.includes("Work"))
    expect(menu).toContain("choose")
  })

  test("main composer: @ suggests accounts and inserts the alias", async () => {
    const { frame, setup: s } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("ping @")
    const menu = await frame((x) => x.includes("@wrk") && x.includes("Work"))
    expect(menu).toContain("choose")
    await s.mockInput.typeText("wr")
    await frame((x) => x.includes("@wrk"))
    s.mockInput.pressTab()
    await frame((x) => x.includes("ping @wrk"))
  })

  test("@ autocomplete inserts @alias; /goal @worker chip + wire payload", async () => {
    const { chatSends, frame, openOrch, setup: s } = await mount()
    await openOrch()
    s.mockInput.pressKey("i")
    await frame((x) => x.includes("▸ CHAT"))
    await s.mockInput.typeText("/goal @wr")
    const menu = await frame((x) => x.includes("@wrk") && x.includes("Work"))
    expect(menu).toContain("auto-approve all")
    s.mockInput.pressTab() // pick @wrk
    await Bun.sleep(60)
    await frame((x) => x.includes("→ worker") && x.includes("@wrk Work"))
    await s.mockInput.typeText(" Ship the notes")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Duyệt"))
    const wire = chatSends().at(-1)!
    expect(wire).toContain("Propose a goal: @wrk Ship the notes")
    expect(wire).toContain("[worker: @wrk Work (account_id: work)]")
  })

  test("/goal --fast passes the fast marker, no questions", async () => {
    const { chatSends, frame, openOrch, setup: s } = await mount()
    await openOrch()
    s.mockInput.pressKey("i")
    await frame((x) => x.includes("▸ CHAT"))
    await s.mockInput.typeText("/goal --fast Tidy the backlog")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Tidy the backlog"))
    expect(chatSends().at(-1)).toContain("[--fast:")
  })

  test("@n1 <text> in chat replies to that item; /alias renames", async () => {
    const { actions, fake, frame, openOrch, setup: s, store } = await mount()
    await openOrch()
    s.mockInput.pressKey("i")
    await frame((x) => x.includes("▸ CHAT"))
    await Bun.sleep(120)
    await s.mockInput.typeText("@n1 project-based")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    await frame(() => actions().some((a) => a.action === "reply_inbox"))
    expect(actions()).toContainEqual(
      { action: "reply_inbox", inbox_id: "oi1", code: "n1", text: "project-based" })
    await s.mockInput.typeText("/alias @wrk work2")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("@work2"))
    expect(actions()).toContainEqual(
      { action: "set_alias", kind: "account", account_id: "work", alias: "work2" })
    expect(store.get().accounts.find((a) => a.id === "work")?.alias).toBe("work2")
  })

  test("g collapses the goals rail, g again expands", async () => {
    const { frame, openOrch, setup: s, store } = await mount()
    await openOrch()
    s.mockInput.pressKey("g")
    await frame(() => !store.get().orchGoalsOpen)
    expect(store.get().orchGoalsOpen).toBe(false)
    s.mockInput.pressKey("g")
    await frame((x) => x.includes("GOALS 2"))
    expect(store.get().orchGoalsOpen).toBe(true)
  })
})

describe("ask→goal cards", () => {
  test("number keys answer questions, send posts answer_questions", async () => {
    const { actions, clickText, frame, openOrch, setup: s } = await mount()
    await openOrch()
    s.mockInput.pressKey("i")
    const f = await frame((x) => x.includes("Cần bạn chốt 2 câu"))
    expect(f).toContain("★ khuyến nghị")
    s.mockInput.pressKey("1") // Q1 -> docs.example.com (recommended)
    await Bun.sleep(80)
    s.mockInput.pressKey("2") // Q2 -> @per Personal
    const ready = await frame((x) => x.includes("Gửi câu trả lời"))
    await clickText(ready, "Gửi câu trả lời")
    await frame(() => actions().some((a) => a.action === "answer_questions"))
    const sent = actions().find((a) => a.action === "answer_questions")!
    expect(sent.answers.length).toBe(2)
    expect(sent.answers[0].answer).toBe("docs.example.com")
  })

  test("spec Sửa seeds the composer; Huỷ dismisses the proposal", async () => {
    const { actions, clickText, frame, openOrch, setup: s } = await mount()
    await openOrch()
    s.mockInput.pressKey("i")
    const f = await frame((x) => x.includes("◆ Spec:") && x.includes("Sửa"))
    await clickText(f, "Sửa")
    await frame((x) => x.includes("sửa spec"))
    const g = await frame((x) => x.includes("Huỷ"))
    await clickText(g, "Huỷ")
    await frame(() => actions().some((a) => a.action === "dismiss_proposal"))
  })
})

describe("/login picker", () => {
  test("main composer: signed-in profile imports", async () => {
    const { fake, frame, setup: s } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("/login")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("Profile 7 · Research"))
    expect(f).toContain("đã đăng nhập muse.ai")
    expect(f).toContain("chưa đăng nhập muse.ai")
    expect(f).toContain("@res Research")
    s.mockInput.pressArrow("down") // Profile 7
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    await frame(() => fake.sent.some((r) => r.method === "login_profile_import"))
    expect(fake.sent.find((r) => r.method === "login_profile_import")!.params)
      .toMatchObject({ browser: "chrome", profile: "Profile 7" })
  })

  test("orchestrator composer: signed-out profile opens, Rescan imports", async () => {
    const { fake, frame, openOrch, setup: s, store } = await mount()
    await openOrch()
    s.mockInput.pressKey("i")
    await frame((x) => x.includes("▸ CHAT"))
    await Bun.sleep(120)
    await s.mockInput.typeText("/login")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Profile 9"))
    s.mockInput.pressArrow("down"); s.mockInput.pressArrow("down"); s.mockInput.pressArrow("down")
    await Bun.sleep(60)
    s.mockInput.pressEnter() // signed out -> open + waiting
    await frame((x) => x.includes("[R] Rescan") && x.includes("[C] Cancel"))
    expect(fake.sent.some((r) => r.method === "login_profile_open")).toBe(true)
    s.mockInput.pressKey("r") // rescan: profile signed in meanwhile -> auto-import
    await frame(() => store.get().accounts.some((a) => a.id === "new-account"))
    expect(fake.sent.some((r) => r.method === "login_profile_import")).toBe(true)
  })

  test("old bridge without login methods: clear fallback message", async () => {
    const { frame, setup: s } = await mount(160, 50, { loginFails: true })
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("/login")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("⟳ Import (auto-scan)"))
    s.mockInput.pressEscape()
    await frame((x) => !x.includes("Login — chọn browser profile"))
  })
})

import { afterEach, describe, expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { App } from "../src/app"
import { Bridge } from "../src/bridge"
import { AppContext } from "../src/context"
import { Controller } from "../src/controller"
import {
  accountLoginProfile, accountNeedsLogin, accountSourceLabel,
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

  test("login profile view + account source helpers keep every detail", () => {
    const p = loginProfileView({
      browser: "chrome", browser_label: "Chrome", profile: "Profile 3",
      profile_name: "Trading Age", login_state: "signed_out",
      account_id: "cp3", account_label: "Chrome Profile 3", account_alias: "cp3",
      identity_name: "Trading Muse", identity_email: "trading.age@example.com",
      error: "cookie database is locked by Chrome",
    } as any)
    expect(p.browserLabel).toBe("Chrome")
    expect(p.profileDir).toBe("Profile 3")
    expect(p.profileName).toBe("Trading Age")
    expect(p.loginState).toBe("signed_out")
    expect(p.loggedIn).toBe(false)
    expect(p.error).toContain("locked")
    expect(p.identityName).toBe("Trading Muse")
    expect(p.email).toBe("trading.age@example.com")
    expect(p.accountId).toBe("cp3")

    const broken: any = {
      id: "cp3", label: "Chrome Profile 3", status: "signed_out",
      connection: "auth_needed", login_browser: "chrome",
      login_profile: "Profile 3", login_profile_name: "Trading Age",
      login_email: "trading.age@example.com",
    }
    expect(accountSourceLabel(broken)).toBe("Chrome · Trading Age (Profile 3)")
    expect(accountSourceLabel({ ...broken, login_profile_name: "Profile 3" }))
      .toBe("Chrome · Profile 3")
    expect(accountSourceLabel({ ...broken, login_browser: "brave", login_profile_name: null }))
      .toBe("Brave · Profile 3")
    expect(accountSourceLabel({ id: "x", label: "X", status: "signed_out" } as any)).toBe("")
    expect(accountNeedsLogin(broken)).toBe(true)
    expect(accountNeedsLogin({ ...broken, connection: "offline", status: "unknown" })).toBe(true)
    expect(accountNeedsLogin({ ...broken, connection: "online", status: "signed_in", activity: "idle" })).toBe(false)
    expect(accountNeedsLogin({ ...broken, connection: "connecting", status: "unknown" })).toBe(false)
    const reopen = accountLoginProfile(broken)!
    expect(reopen).toMatchObject({ browser: "chrome", profile: "Profile 3", logged_in: false })
    expect(accountLoginProfile({ id: "x", label: "X", status: "signed_out" } as any)).toBeNull()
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
    const f = await frame((x) => x.includes("Trading Age"))
    const flat = f.replace(/[│┃╭╮╰╯─]/g, " ").replace(/\s+/g, " ")
    // Full profile name, directory, state, matched account, identity
    // and email all render — wrapped, never ellipsised away.
    expect(flat).toContain("Research — thị trường châu Á và các sàn giao dịch dài hạn · Chrome")
    expect(flat).toContain("Profile 7 · đã đăng nhập muse.ai · khớp @res Research")
    expect(flat).toContain("research@example.com")
    expect(flat).toContain("chưa đăng nhập muse.ai")
    expect(flat).toContain("Trading Age · Chrome")
    expect(flat).toContain("Profile 3 · chưa đăng nhập muse.ai · khớp @cp3 Chrome Profile 3")
    expect(flat).toContain("trading.age@example.com")
    expect(flat).toContain("không rõ trạng thái đăng nhập")
    expect(flat).toContain("reading Edge profiles directly is macOS-only; sign in with Chrome or use the dedicated sign-in window instead")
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

describe("broken account source profile (sidebar + overview)", () => {
  test("sidebar: offline/auth accounts show source profile + Mở profile; unknown shows Rescan", async () => {
    const { fake, frame, setup: s, clickText } = await mount(160, 50, { brokenAccounts: true })
    const f = await frame((x) => x.includes("Mở profile") && x.includes("chưa rõ profile"))
    const flat = f.replace(/[│┃╭╮╰╯─]/g, " ").replace(/\s+/g, " ")
    expect(flat).toContain("Chrome · Trading")
    expect(flat).toContain("Age (Profile 3)")
    expect(flat).toContain("chưa rõ profile —")
    // Online accounts keep their single line: no source sub-line.
    expect(flat).not.toContain("Chrome · Personal (Default)")
    await clickText(f, "Mở profile")
    const waiting = await frame((x) => x.includes("Đang chờ đăng nhập muse.ai"))
    expect(waiting.replace(/\s+/g, " ")).toContain("Chrome · Trading Age (Profile 3)")
    expect(fake.sent.find((r) => r.method === "login_profile_open")!.params)
      .toMatchObject({ browser: "chrome", profile: "Profile 3" })
    s.mockInput.pressKey("r") // rescan: sign-in landed -> auto-import, picker closes
    await frame((x) => !x.includes("Login — chọn browser profile"))
    expect(fake.sent.some((r) => r.method === "login_profile_import")).toBe(true)
  })

  test("sidebar Rescan (no metadata) opens the picker", async () => {
    const { fake, frame, setup: s } = await mount(160, 50, { brokenAccounts: true })
    const f = await frame((x) => x.includes("chưa rõ profile"))
    const lines = f.split("\n")
    const y = lines.findIndex((l) => l.includes("chưa rõ profile"))
    await s.mockMouse.click(lines[y]!.lastIndexOf("Rescan") + 1, y)
    await frame((x) => x.includes("Login — chọn browser profile"))
    expect(fake.sent.some((r) => r.method === "login_profiles")).toBe(true)
  })

  test("accounts overview: source + email + error reason + open-profile button", async () => {
    const { ctl, fake, frame, setup: s } = await mount(160, 50, { brokenAccounts: true })
    await frame((x) => x.includes("Message your Muse"))
    ctl.openAccountsOverview()
    const f = await frame((x) => x.includes("Accounts overview") && x.includes("trading.age@example.com"))
    const flat = f.replace(/[│┃╭╮╰╯─]/g, " ").replace(/\s+/g, " ")
    expect(flat).toContain("Chrome · Personal (Default) · personal@example.com")
    expect(flat).toContain("Chrome · Trading Age (Profile 3) · trading.age@example.com")
    expect(flat).toContain("saved login was refused by muse.ai (401) — sign in again in the source profile")
    expect(flat).toContain("chưa rõ profile nguồn")
    expect(flat).toContain("Mở profile")
    // Click the overview card's button (right of the sidebar).
    const lines = f.split("\n")
    const y = lines.findIndex((l) => l.indexOf("Mở profile", 40) >= 0)
    expect(y).toBeGreaterThanOrEqual(0)
    await s.mockMouse.click(lines[y]!.indexOf("Mở profile", 40) + 1, y)
    await frame((x) => x.includes("Đang chờ đăng nhập muse.ai"))
    expect(fake.sent.find((r) => r.method === "login_profile_open")!.params)
      .toMatchObject({ browser: "chrome", profile: "Profile 3" })
  })
})

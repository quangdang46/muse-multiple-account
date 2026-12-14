import { afterEach, describe, expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { App } from "../src/app"
import { Bridge } from "../src/bridge"
import { AppContext } from "../src/context"
import { Controller } from "../src/controller"
import type { Approval, FileRef } from "../src/protocol"
import { Store } from "../src/store"
import { createFakeTransport, type FakeOptions } from "./fake"

let setup: Awaited<ReturnType<typeof testRender>> | null = null

function approval(overrides: Partial<Approval> = {}): Approval {
  return {
    id: "ap-1", session_id: null, title: "Review this action", action: "Post a comment",
    summary: "Muse wants to post a comment.",
    details: [{ label: "Destination", value: "issue 1" }],
    expires_at_ms: null, revision: 1,
    options: [
      { kind: "allow_once", label: "Allow once" },
      { kind: "allow_always_scoped", label: "Always allow", scope: "site" },
      { kind: "deny", label: "Deny" },
    ],
    ...overrides,
  }
}

afterEach(() => {
  setup?.renderer.destroy()
  setup = null
})

async function mount(width = 120, height = 36, opts: FakeOptions = {}) {
  const store = new Store()
  const fake = createFakeTransport({ streamMs: 2, ...opts })
  const ctl = new Controller(new Bridge(fake), store)
  let quit = false
  ctl.onQuit = () => (quit = true)
  setup = await testRender(
    <AppContext.Provider value={{ ctl, store }}>
      <App />
    </AppContext.Provider>,
    { width, height, exitOnCtrlC: false },
  )
  // Store updates arrive from bridge callbacks, outside act(); real frames are what we assert on.
  ;(globalThis as any).IS_REACT_ACT_ENVIRONMENT = false
  await ctl.boot()
  // Markdown and bridge replies settle over several ticks, so poll real frames.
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
  return { store, ctl, fake, setup: setup!, frame, quit: () => quit }
}

describe("App", () => {
  test("shows the chat list, transcript and composer", async () => {
    const { frame } = await mount(144)
    const f = await frame((x) => x.includes("Pick up the sourdough starter") && x.includes("Trip to Lisbon"))
    expect(f).toMatch(/Chats +\+ New/)
    expect(f).toContain("Message your Muse")
    expect(f).toContain("online")
  })

  test("many image previews share one resize listener", async () => {
    const { setup: s, frame, store } = await mount(144, 44)
    await frame((x) => x.includes("Message your Muse"))
    const before = s.renderer.listenerCount("resize")
    // Each ImagePreview used to call useTerminalDimensions(), adding a
    // renderer resize listener per image until Bun's MaxListeners warning
    // painted over the UI. Dims now come from one App-level subscription.
    store.set({
      messages: Array.from({ length: 15 }, (_, i) => ({
        seq: 1000 + i, id: `img-${i}`, role: "assistant" as const, text: `photo ${i}`,
        at_ms: Date.now(), final: true, push: false,
        files: [{ path: `sandbox://workspace/photo-${i}.png`, kind: "image", mime: "image/png", byte_len: 1234 }],
      })),
    })
    await frame((x) => x.includes("photo 14"))
    await Bun.sleep(100)
    expect(s.renderer.listenerCount("resize")).toBe(before)
    expect(before).toBeLessThanOrEqual(3)
  })

  test("status line fits at 100 cols with hints yielded; failed quota retries on click and Ctrl+U", async () => {
    const origError = console.error
    console.error = () => {}
    try {
      const { setup: s, frame, store, fake } = await mount(100, 36, {
        chromeImport: false,
        usage: { personal: { usage: { plan: "Plus", percent_used: null, quota_known: false }, error: null } },
      })
      const f = await frame((x) => x.includes("quota ! Ctrl+U"))
      const footer = f.split("\n").find((l) => l.includes("quota !"))!
      // Compact status, no hint labels crowding it.
      expect(footer).toContain("@per")
      expect(footer).toContain("● idle")
      expect(footer).toContain("Ctrl+K")
      expect(footer).not.toContain("Call Muse")
      expect(footer).not.toContain("Palette")
      expect(footer).not.toContain("Help")
      const usageCount = () => fake.sent.filter((r: any) =>
        r.method === "account_usage" && r.params.account_id === "personal").length
      const before = usageCount()
      // Clicking the failed quota retries instead of opening detail.
      const lines = f.split("\n")
      const y = lines.findIndex((l) => l.includes("quota !"))
      await s.mockMouse.click(lines[y]!.indexOf("quota !") + 1, y)
      await frame(() => usageCount() > before && store.get().overlay === null)
      // Ctrl+U force-retries too.
      const before2 = usageCount()
      s.mockInput.pressKey("u", { ctrl: true })
      await frame(() => usageCount() > before2)
    } finally {
      console.error = origError
    }
  })

  test("account usage badges show percent and unlimited", async () => {
    const { frame } = await mount(144)
    const f = await frame((x) => x.includes("Accounts") && x.includes("28%") && x.includes("∞"))
    expect(f).toContain("Personal")
    expect(f).toContain("Work")
    // One line per account: the plan/reset text no longer takes a
    // subline in the docked sidebar. It lives in the status line
    // under the composer instead, with the quota bar and reset.
    const side = f.split("\n").map((l) => l.slice(0, 39)).join("\n")
    expect(side).not.toContain("Plus")
    expect(f).toContain("28%")
    expect(f).toMatch(/reset 2d 23h/)
    expect(f).toContain("● idle")
  })

  test("sidebar accounts are one icon line each; header fleet is icon counts", async () => {
    const { frame } = await mount(144, 44)
    // Fake fleet: Personal idle, Work blocked on approval, Research
    // working for about two minutes. Status is an icon on the row
    // itself — no second "idle"/"working 2m" line under any account.
    const spin = /[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]/
    const f = await frame((x) => x.includes("Research") && x.includes("⚠1") && x.includes("28%") && x.includes("∞"))
    const side = f.split("\n").map((l) => l.slice(0, 39))
    // Line 0 is the header, which also names the focused account.
    const at = (label: string) => 1 + side.slice(1).findIndex((l) => l.includes(label))
    const [personal, work, research] = [at("Personal"), at("Work"), at("Research")]
    expect(work).toBe(personal + 1)
    expect(research).toBe(work + 1)
    expect(side[personal]).toContain("●")
    expect(side[personal]).toMatch(/28%\s+2\s+aa:off\s+\^1/)
    expect(side[work]).toContain("⚠")
    expect(side[work]).toMatch(/∞\s+1\s+aa:all\s+\^2/)
    expect(side[research]).toMatch(new RegExp(`${spin.source}\\d+m`))
    expect(side[research]).toContain("^3")
    for (const i of [personal, work, research]) {
      expect(side[i]).toContain("✎")
      expect(side[i]).toContain("✕")
    }
    const sidebar = side.join("\n")
    expect(sidebar).not.toContain("idle")
    expect(sidebar).not.toContain("working")
    expect(sidebar).not.toContain("approval")
    // Fleet summary is icon + count in the sidebar, short form (no
    // idle tail) in the header.
    expect(sidebar).toMatch(new RegExp(`${spin.source}1 · ⚠1 · ●1`))
    expect(f.split("\n")[0]).toContain("⠋1 · ⚠1")
    expect(f.split("\n")[0]).not.toContain("working")
    // The spinner actually animates: a later frame shows a different
    // braille frame on the working row.
    const first = side[research]!.match(spin)![0]
    await frame((x) => {
      const line = x.split("\n").map((l) => l.slice(0, 39)).find((l) => l.includes("Research"))
      const m = line?.match(spin)
      return !!m && m[0] !== first
    })
  })

  test("sidebar renders an icon per account state; broken accounts get a source line", async () => {
    const { frame, store } = await mount(144, 44)
    await frame((x) => x.includes("Research"))
    const now = Date.now()
    const row = (id: string, label: string, patch: object) => ({
      id, label, status: "signed_in", connection: "online", has_cookies: true,
      unread: 0, approvals: 0, pending_approvals: 0, working: false, thinking: false,
      working_since: null, ...patch,
    }) as any
    store.set({ accounts: [
      row("off", "OfflineAcct", { connection: "offline", activity: "offline" }),
      row("sign", "SigninAcct", { connection: "auth_needed", status: "signed_out", activity: "auth" }),
      row("conn", "ConnectingAcct", { connection: "connecting", status: "unknown", activity: "connecting" }),
      row("tool", "ToolAcct", { activity: "tool", working: true, thinking: true, working_since: now - 45_000 }),
      row("browse", "BrowserAcct", { activity: "browser", working: true, thinking: true, working_since: now - 60_000 }),
      row("idle", "IdleAcct", { activity: "idle" }),
    ] })
    const spin = /[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]/
    const f = await frame((x) => x.includes("IdleAcct") && x.includes("◌1"))
    const side = f.split("\n").map((l) => l.slice(0, 39))
    const line = (label: string) => side.find((l) => l.includes(label))!
    const labels = ["OfflineAcct", "SigninAcct", "ConnectingAcct", "ToolAcct", "BrowserAcct", "IdleAcct"]
    const indices = labels.map((label) => side.findIndex((l) => l.includes(label)))
    // One line each, except offline/sign-in accounts carry a source
    // sub-line ("chưa rõ profile — Rescan" here: no login metadata).
    expect(indices).toEqual([0, 2, 4, 5, 6, 7].map((n) => indices[0]! + n))
    expect(side[indices[0]! + 1]).toContain("chưa rõ profile")
    expect(side[indices[1]! + 1]).toContain("Rescan")
    expect(line("OfflineAcct")).toMatch(/✕\s+OfflineAcct/)
    expect(line("SigninAcct")).toMatch(/!\s+SigninAcct/)
    expect(line("ConnectingAcct")).toMatch(/◌\s+ConnectingAcct/)
    expect(line("ToolAcct")).toMatch(new RegExp(`${spin.source}\\d+s\\s+ToolAcct`))
    expect(line("BrowserAcct")).toMatch(new RegExp(`${spin.source}\\d+m\\s+BrowserAcct`))
    expect(line("IdleAcct")).toMatch(/●\s+IdleAcct/)
    expect(side.join("\n")).toMatch(new RegExp(`${spin.source}2 · ✕1 · !1 · ◌1 · ●1`))
  })

  test("sidebar hints account actions; ↑ selects an account, x removes it", async () => {
    const { setup: s, frame, store } = await mount(144, 44)
    const f = await frame((x) => x.includes("Accounts") && x.includes("Work"))
    expect(f).toContain("⟳ import · ✎ rename · ✕ remove")

    // Tab into the sidebar, ↑ past the first chat lands on the last
    // account (Research, auto-imported at boot); ↑ again reaches Work.
    await frame((x) => x.includes("Research"))
    s.mockInput.pressTab()
    await Bun.sleep(60)
    s.mockInput.pressArrow("up")
    await frame((x) => x.includes("›") && x.includes("x Remove"))
    expect(store.get().sidebarAccountIndex).toBe(2)
    s.mockInput.pressArrow("up")
    await Bun.sleep(60)
    expect(store.get().sidebarAccountIndex).toBe(1)
    s.mockInput.pressKey("x")
    await frame((x) => x.includes("Remove Work?"))
    expect(store.get().overlay?.kind).toBe("confirm")
    s.mockInput.pressEscape()
    await Bun.sleep(60)
    // r on the selected account opens its rename prompt.
    s.mockInput.pressKey("r")
    await frame((x) => x.includes("Rename Work"))
    const overlay = store.get().overlay
    if (overlay?.kind === "prompt") expect(overlay.target).toBe("work")
  })

  test("sidebar ✎ renames and ✕ removes that account without switching; version footer shows", async () => {
    const { setup: s, frame, store, ctl } = await mount(144, 44)
    const f = await frame((x) => x.includes("Work") && x.includes("✎") && x.includes("✕") && x.includes("⟳ Import") && x.includes("muse-cli 0.0.0-test"))
    expect(store.get().activeAccountId).toBe("personal")
    let lines = f.split("\n")
    let y = lines.findIndex((l) => l.includes("Work") && l.includes("✎"))
    await s.mockMouse.click(lines[y]!.indexOf("✎"), y)
    await frame((x) => x.includes("Rename Work"))
    expect(store.get().overlay?.kind).toBe("prompt")
    expect((store.get().overlay as any).target).toBe("work")
    expect(store.get().activeAccountId).toBe("personal")
    ctl.setOverlay(null)
    const f2 = await frame((x) => x.includes("Work") && x.includes("✕") && !x.includes("Rename Work"))
    lines = f2.split("\n")
    y = lines.findIndex((l) => l.includes("Work") && l.includes("✕"))
    await s.mockMouse.click(lines[y]!.indexOf("✕"), y)
    const confirm = await frame((x) => x.includes("Remove Work?") && x.includes("Remove + purge"))
    expect(confirm).toContain("Remove keeps its saved")
    expect(store.get().overlay?.kind).toBe("confirm")
    // Clicking ✕ must not focus Work first.
    expect(store.get().activeAccountId).toBe("personal")
  })

  test("connect dialog only offers rescanning Chrome profiles", async () => {
    const { setup: s, frame, store, ctl, fake } = await mount(144, 44)
    await frame((x) => x.includes("Accounts") && x.includes("Research"))
    ctl.askConnect("work")
    const f = await frame((x) => x.includes("Rescan Chrome profiles"))
    expect(f).toContain("any Chrome profile")
    expect(f).not.toContain("Open Chrome to sign in")
    expect(f).not.toContain("default browser")
    expect(f).not.toContain("Copy sign-in URL")
    const before = fake.sent.filter((r: any) => r.method === "accounts_sync_chrome").length
    s.mockInput.pressEnter()
    await frame(() => fake.sent.filter((r: any) => r.method === "accounts_sync_chrome").length > before)
    expect(fake.sent.some((r: any) => r.method === "login")).toBe(false)
    expect(store.get().overlay?.kind).toBe("connect")
  })

  test("accounts overview shows cards with meter, expiry warning and actions", async () => {
    const { setup: s, frame, store, ctl, fake } = await mount(144, 44)
    await frame((x) => x.includes("Accounts") && x.includes("28%"))
    ctl.openAccountsOverview()
    const f = await frame((x) => x.includes("Accounts overview") && x.includes("login expires in"))
    // Card per account: identity, pill, quota meter + plan, activity, expiry.
    expect(f).toContain("Personal")
    expect(f).toContain("Test Muse")
    expect(f).toContain("online")
    expect(f).toContain("████")
    expect(f).toContain("28% used")
    expect(f).toContain("Plus")
    expect(f).toContain("Work")
    expect(f).toContain("unlimited")
    // Fleet summary on top; cards carry activity + duration, not the
    // old thinking…/idle wording.
    expect(f).toContain("1 working · 1 approval · 1 idle")
    expect(f).toContain("⚠ approval")
    expect(f).toContain("working 2m")
    expect(f).toContain("idle")
    expect(f).not.toContain("thinking…")
    expect(f).toContain("checked")
    expect(store.get().overlay?.kind).toBe("accounts")

    // Keyboard: down to Work, Enter opens its action list, c checks it.
    s.mockInput.pressArrow("down")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Actions for Work") && x.includes("Remove + purge"))
    s.mockInput.pressArrow("down")
    await Bun.sleep(60)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("✓ Work: signed in"))
    expect(fake.sent.some((r: any) => r.method === "account_check" && r.params.account_id === "work")).toBe(true)

    // Rescan (l) scans Chrome profiles for auto-import.
    const syncsBefore = fake.sent.filter((r: any) => r.method === "accounts_sync_chrome").length
    s.mockInput.pressKey("l")
    await frame(() => fake.sent.filter((r: any) => r.method === "accounts_sync_chrome").length > syncsBefore)
  })

  test("typing and Enter sends, and the reply renders", async () => {
    const { setup: s, frame, fake } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("ping")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("You said ping"))
    expect(fake.sent.find((r) => r.method === "send")?.params.text).toBe("ping")
  })

  test("a staged image shows a chip, Esc removes it, Enter sends it", async () => {
    const { setup: s, frame, fake, ctl, store } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    const { attachmentFromBytes } = await import("../src/attach")
    const png = new Uint8Array(Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=",
      "base64"))
    ctl.addAttachment(attachmentFromBytes(png, "image/png", "shot.png"))
    const chip = await frame((x) => x.includes("IMG shot.png"))
    expect(chip).toContain("Enter sends")
    // Esc unstages it again.
    s.mockInput.pressEscape()
    await frame((x) => !x.includes("IMG shot.png"))
    expect(ctl.attachments()).toHaveLength(0)
    // Stage again and send with text: attachments ride the send request.
    ctl.addAttachment(attachmentFromBytes(png, "image/png", "shot.png"))
    await frame((x) => x.includes("IMG shot.png"))
    await s.mockInput.typeText("look at this")
    s.mockInput.pressEnter()
    await frame(() => fake.sent.some((r: any) => r.method === "send"))
    const send = fake.sent.find((r: any) => r.method === "send")
    expect(send.params.text).toBe("look at this")
    expect(send.params.attachments).toHaveLength(1)
    expect(send.params.attachments[0].filename).toBe("shot.png")
    expect(send.params.attachments[0].mime_type).toBe("image/png")
    expect(ctl.attachments()).toHaveLength(0)
    expect(store.get().pending[0]?.attachments?.[0]?.filename ?? "shot.png").toBe("shot.png")
  })

  test("composer drafts stay with their account when switching", async () => {
    const { setup: s, frame, store, ctl } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    expect(store.get().activeAccountId).toBe("personal")
    await s.mockInput.typeText("personal draft xyz")
    await frame((x) => x.includes("personal draft xyz"))

    await ctl.switchAccount("work")
    const work = await frame((x) => store.get().activeAccountId === "work" && x.includes("Message your Muse"))
    expect(work).not.toContain("personal draft xyz")
    await s.mockInput.typeText("work draft abc")
    await frame((x) => x.includes("work draft abc"))

    await ctl.switchAccount("personal")
    const back = await frame((x) => store.get().activeAccountId === "personal" && x.includes("personal draft xyz"))
    expect(back).not.toContain("work draft abc")
    expect(store.get().composerDrafts).toEqual({ personal: "personal draft xyz", work: "work draft abc" })
  })

  test("Ctrl+K opens the palette and Esc closes it", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    expect(store.get().overlay?.kind).toBe("palette")
    s.mockInput.pressEscape()
    await frame(() => store.get().overlay === null)
  })

  test("Tab moves into the chat list and Enter opens a chat", async () => {
    const { setup: s, frame, store } = await mount(144)
    await frame((x) => x.includes("Trip to Lisbon"))
    s.mockInput.pressTab()
    await s.renderOnce()
    expect(store.get().focus).toBe("sidebar")
    s.mockInput.pressArrow("down")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Sintra, easily"))
    expect(store.get().chat.session_id).toBe("s-lisbon")
  })

  test("the feed panel lists units and reacts with l", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("/feed")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Your morning edition"))
    await s.mockInput.typeText("l")
    await frame((x) => x.includes("liked"))
    expect(fake.sent.find((r) => r.method === "feed_react")?.params).toEqual({ account_id: "personal", unit: "u1", reaction: "like" })
    expect(store.get().view).toBe("feed")
  })

  test("renaming from the chat list stays in the list and keeps the open chat", async () => {
    const { setup: s, frame, store } = await mount(144)
    await frame((x) => x.includes("Trip to Lisbon"))
    s.mockInput.pressTab()
    await frame(() => store.get().focus === "sidebar")
    s.mockInput.pressArrow("down")
    s.mockInput.pressKey("r")
    await frame((x) => x.includes("Rename chat"))
    for (let i = 0; i < "Trip to Lisbon".length; i++) s.mockInput.pressBackspace()
    await s.mockInput.typeText("Porto instead")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Porto instead") && !x.includes("Rename chat"))
    expect(store.get().focus).toBe("sidebar")
    expect(store.get().chat.session_id).toBeNull()
  })

  test("a feature the account lacks shows a calm notice, not a retry", async () => {
    const { setup: s, frame } = await mount(120, 36, { mailOff: true })
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("/mail")
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("isn't turned on for this account"))
    expect(f).toContain("doesn't have its own inbox yet")
    expect(f).not.toContain("press r to retry")
    expect(f).not.toContain("Select a thread")
  })

  test("Tab completes a slash command and keeps focus in the message box", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("/ren")
    await frame((x) => x.includes("Rename this chat"))
    s.mockInput.pressTab()
    await s.renderOnce()
    expect(store.get().focus).toBe("composer")
    await s.mockInput.typeText("pr")
    const f = await frame((x) => x.includes("/rename pr"))
    expect(f).not.toContain("Rename chat")
    expect(store.get().focus).toBe("composer")
  })

  test("slash arguments autocomplete: /auto-approve, arrows to all, Enter fills then runs", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("/auto-approve ")
    const menu = await frame((x) => x.includes("Always ask before permissions"))
    expect(menu).toContain("Auto-approve read-only actions")
    expect(menu).toContain("Tab/Enter fill")
    s.mockInput.pressArrow("down")
    s.mockInput.pressArrow("down")
    await s.renderOnce()
    // Enter fills the suggestion instead of sending it as a message.
    s.mockInput.pressEnter()
    await frame((x) => x.includes("/auto-approve all") && !x.includes("Always ask"))
    expect(fake.sent.some((r) => r.method === "account_auto_approve")).toBe(false)
    // A space reopens the menu with account names, focused one marked.
    await s.mockInput.typeText(" ")
    const accounts = await frame((x) => x.includes("● focused"))
    expect(accounts).toContain("Work")
    s.mockInput.pressEscape()
    await frame((x) => !x.includes("● focused"))
    // Backspace the space, Enter now runs the completed command.
    s.mockInput.pressBackspace()
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Auto-approve all for Personal"))
    expect(store.get().accounts.find((a) => a.id === "personal")?.auto_approve).toBe("all")
  })

  test("a narrow terminal hides the chat list", async () => {
    const { frame } = await mount(60, 24)
    const f = await frame((x) => x.includes("Message your Muse"))
    expect(f).not.toContain("Trip to Lisbon")
  })

  test("an 80-column terminal hides the chat list until Tab peeks at it", async () => {
    const { setup: s, frame, store } = await mount(80, 24)
    await frame((x) => x.includes("Message your Muse"))
    expect(s.captureCharFrame()).not.toContain("Trip to Lisbon")
    s.mockInput.pressTab()
    await frame((x) => x.includes("Trip to Lisbon"))
    expect(store.get().focus).toBe("sidebar")
    s.mockInput.pressTab()
    await frame((x) => !x.includes("Trip to Lisbon"))
    s.mockInput.pressKey("b", { ctrl: true })
    await frame((x) => x.includes("Trip to Lisbon"))
    expect(store.get().sidebarOpen).toBe(true)
  })

  test("the sign-in screen appears without a login", async () => {
    const { frame } = await mount(100, 30, { authFails: true, chromeImport: false })
    const f = await frame((x) => x.includes("signed in"))
    expect(f).toContain("rescan Chrome profiles")
  })

  test("Ctrl+G records and Ctrl+G again puts the transcript in the box without sending it", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("🎙 Ctrl+G"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("🎙 REC Ctrl+G"))
    expect(store.get().dictation).toBe("recording")
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("Hello from dictation."))
    expect(store.get().dictation).toBe("idle")
    expect(fake.sent.some((r) => r.method === "send")).toBe(false)
  })

  test("clicking the mic starts dictation, and clicking it again stops it", async () => {
    const { setup: s, frame, store, fake } = await mount()
    const at = (f: string, text: string) => {
      const lines = f.split("\n")
      const y = lines.findIndex((l) => l.includes(text))
      return [lines[y]!.indexOf(text) + 1, y] as const
    }
    const idle = await frame((x) => x.includes("🎙 Ctrl+G"))
    await s.mockMouse.click(...at(idle, "🎙"))
    const rec = await frame((x) => x.includes("🎙 REC Ctrl+G"))
    expect(store.get().dictation).toBe("recording")
    await s.mockMouse.click(...at(rec, "🎙"))
    await frame((x) => x.includes("Hello from dictation."))
    expect(store.get().dictation).toBe("idle")
    expect(fake.sent.some((r) => r.method === "send")).toBe(false)
  })

  test("dictation inserts at the cursor without duplicating the surrounding draft", async () => {
    const { setup: s, frame, fake } = await mount()
    await frame((x) => x.includes("🎙 Ctrl+G"))
    await s.mockInput.typeText("abcdef")
    for (let i = 0; i < 3; i++) s.mockInput.pressArrow("left")
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("🎙 REC Ctrl+G"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("abc Hello from dictation. def"))
    s.mockInput.pressEnter()
    expect(fake.sent.find((r) => r.method === "send")?.params.text).toBe("abc Hello from dictation. def")
  })

  test("a transcript survives leaving Chat while recording", async () => {
    const { setup: s, frame, fake } = await mount()
    await frame((x) => x.includes("🎙 Ctrl+G"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("🎙 REC Ctrl+G"))
    s.mockInput.pressKey("2", { meta: true })
    await frame((x) => x.includes("Your morning edition"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("Transcript ready in Chat."))
    s.mockInput.pressKey("1", { meta: true })
    await frame((x) => x.includes("Hello from dictation."))
    expect(fake.sent.some((r) => r.method === "send")).toBe(false)
  })

  test("Ctrl+G stops dictation even with an overlay open", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("🎙 Ctrl+G"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("🎙 REC Ctrl+G"))
    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    await s.mockInput.typeText("dictation")
    await frame((x) => x.includes("Stop dictation"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame(() => store.get().dictation === "idle")
    s.mockInput.pressEscape()
    await frame((x) => x.includes("Hello from dictation."))
  })

  test("the palette offers dictation", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("🎙 Ctrl+G"))
    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    await s.mockInput.typeText("dictate")
    await frame((x) => x.includes("Dictate a message"))
    s.mockInput.pressEnter()
    await frame(() => store.get().dictation === "recording")
  })

  test("dictation shows partial text while the user is speaking", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("🎙 Ctrl+G"))
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("Streaming words"))
    expect(store.get().dictationPartial).toBe("Streaming words")
    s.mockInput.pressKey("g", { ctrl: true })
    await frame((x) => x.includes("Hello from dictation."))
    expect(store.get().dictationPartial).toBe("")
  })

  test("a dictation failure explains what is missing", async () => {
    const { setup: s, frame } = await mount(120, 36, { dictationFails: true })
    await frame((x) => x.includes("🎙 Ctrl+G"))
    s.mockInput.pressKey("g", { ctrl: true })
    const f = await frame((x) => x.includes("No microphone recorder found"))
    expect(f).toContain("arecord")
    expect(s.captureCharFrame()).toContain("🎙 Ctrl+G")
  })

  test("Ctrl+C clears a draft first, then quits", async () => {
    const { setup: s, frame, quit } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    await s.mockInput.typeText("half a thought")
    await frame((x) => x.includes("half a thought"))
    s.mockInput.pressCtrlC()
    await frame((x) => !x.includes("half a thought"))
    expect(quit()).toBe(false)
    s.mockInput.pressCtrlC()
    expect(quit()).toBe(true)
  })

  test("Ctrl+R quotes a message and the reply sends in_reply_to", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Quote a message"))
    expect(store.get().overlay?.kind).toBe("quote")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))
    const target = store.get().quote!
    expect(target.role).toBe("assistant")
    expect(target.id).toBe("assistant-13")
    await s.mockInput.typeText("which one?")
    s.mockInput.pressEnter()
    await frame((x) => !x.includes("Replying to Muse"))
    expect(store.get().quote).toBeNull()
    const sent = fake.sent.find((r) => r.method === "send")
    expect(sent?.params?.text).toBe("which one?")
    expect(sent?.params?.in_reply_to).toBe("assistant-13")
  })

  test("a reply shows its quoted message above the bubble", async () => {
    const { setup: s, frame } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Quote a message"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))
    await s.mockInput.typeText("which one?")
    s.mockInput.pressEnter()
    const f = await frame((x) => x.includes("Muse: Sure, here's a draft") && x.includes("which one?"))
    expect(f).toContain("You")
  })

  test.each([144, 80])("picking a quote from the sidebar returns to the composer at %i cols", async (width) => {
    const { setup: s, frame, store, fake } = await mount(width)
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressTab()
    await frame(() => store.get().focus === "sidebar")
    expect(store.get().sidebarPeek).toBe(width < 144)
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Quote a message"))
    s.mockInput.pressEnter()
    await frame(() => store.get().overlay === null)
    expect(store.get().focus).toBe("composer")
    expect(store.get().sidebarPeek).toBe(false)
    await frame((x) => x.includes("Replying to Muse"))
    await s.mockInput.typeText("back to composing")
    s.mockInput.pressEnter()
    await frame(() => fake.sent.some((r) => r.method === "send"))
    expect(fake.sent.find((r) => r.method === "send")?.params)
      .toEqual({ account_id: "personal", text: "back to composing", in_reply_to: "assistant-13" })
  })

  test("a sent bubble renders before the reply without Sending, other scopes stay hidden", async () => {
    const { frame, store } = await mount(120, 36)
    await frame((x) => x.includes("Message your Muse"))
    const now = Date.now()
    store.set({
      messages: [
        { seq: 20, id: "u20", role: "user", text: "earlier", at_ms: now - 3000, final: true, push: false, files: [] },
        { seq: 22, id: "a22", role: "assistant", text: "the reply", at_ms: now - 1000, final: true, push: false, files: [] },
      ],
      pending: [
        { key: "sent1", text: "confirmed send", at_ms: now - 2000, account_id: "personal",
          session_id: null, after_seq: 20, baseline: 20, sent: true },
        { key: "other1", text: "other account bubble", at_ms: now - 2000, account_id: "work",
          session_id: null, after_seq: 20 },
        { key: "other2", text: "other chat bubble", at_ms: now - 2000, account_id: "personal",
          session_id: "s-lisbon", after_seq: 20 },
      ],
    })
    const f = await frame((x) => x.includes("confirmed send") && x.includes("the reply"))
    expect(f.indexOf("confirmed send")).toBeLessThan(f.indexOf("the reply"))
    expect(f).not.toContain("Sending…")
    expect(f).not.toContain("other account bubble")
    expect(f).not.toContain("other chat bubble")
  })

  test("an echo with the same text but a different quote leaves the failed send", async () => {
    const { ctl, frame, store } = await mount(120, 36, { failFirstSend: true })
    await ctl.send("same text", "assistant-11")
    const failed = store.get().pending[0]!
    expect(failed.failed).toBe(true)
    await ctl.send("same text", "assistant-13")
    await frame(() => store.get().messages.some((m) => m.role === "user" && m.reply_to === "assistant-13"))
    expect(store.get().pending).toEqual([failed])
  })

  test("quick replies and retries don't consume a quote armed in the composer", async () => {
    const { setup: s, ctl, fake, frame, store } = await mount(120, 36, { failFirstSend: true })
    await ctl.send("retry me", "assistant-11")
    const failed = store.get().pending[0]!
    expect(failed.failed).toBe(true)
    ctl.setQuote({ id: "assistant-13", role: "assistant" })
    await frame((x) => x.includes("Replying to Muse"))
    await ctl.send("quick reply")
    expect(store.get().quote?.id).toBe("assistant-13")
    ctl.retry(failed.key)
    expect(store.get().quote?.id).toBe("assistant-13")
    await s.mockInput.typeText("composed reply")
    s.mockInput.pressEnter()
    await frame(() => fake.sent.filter((r) => r.method === "send").length === 4)
    expect(store.get().quote).toBeNull()
    expect(fake.sent.filter((r) => r.method === "send").slice(1).map((r) => r.params)).toEqual([
      { account_id: "personal", text: "quick reply" },
      { account_id: "personal", text: "retry me", in_reply_to: "assistant-11" },
      { account_id: "personal", text: "composed reply", in_reply_to: "assistant-13" },
    ])
  })

  const quoteFiles: [string, FileRef][] = [
    ["Seat map PDF", { path: "sandbox://workspace/seats.pdf", label: "Seat map PDF" }],
    ["photo one.jpg", { path: "sandbox://workspace/photo%20one.jpg" }],
  ]
  test.each(quoteFiles)("quotes attachment-only messages as %s", async (label, file) => {
    const { setup: s, fake, frame, store } = await mount()
    fake.emitEvent("message", { session_id: null, message: {
      id: "assistant-file", seq: 14, role: "assistant", text: "", at_ms: Date.now(),
      final: true, push: false, files: [file],
    } })
    await frame(() => store.get().messages.some((m) => m.id === "assistant-file"))
    s.mockInput.pressKey("r", { ctrl: true })
    const picker = await frame((x) => x.includes("Quote a message"))
    expect(picker).toMatch(new RegExp("› Muse +" + label.replace(".", "\\.")))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse: " + label))
    await s.mockInput.typeText("about that file")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Muse: " + label) && x.includes("about that file"))
    expect(fake.sent.find((r) => r.method === "send")?.params.in_reply_to).toBe("assistant-file")
  })

  test("the quote picker only lists the open chat's messages", async () => {
    const { setup: s, frame, store } = await mount(144)
    await frame((x) => x.includes("Trip to Lisbon"))
    s.mockInput.pressTab()
    await s.renderOnce()
    s.mockInput.pressArrow("down")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Sintra, easily"))
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Quote a message"))
    const f = s.captureCharFrame()
    expect(f).toContain("Sintra")
    expect(f).not.toContain("sourdough starter")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))
    expect(store.get().chat.session_id).toBe("s-lisbon")
  })

  test("Ctrl+R quotes the message a drag selection started in", async () => {
    const { setup: s, frame, store } = await mount()
    const f = await frame((x) => x.includes("10:00 design review"))
    const lines = f.split("\n")
    const y = lines.findIndex((l) => l.includes("10:00 design review"))
    const x = lines[y]!.indexOf("10:00 design review")
    // The row renders "10:00" for the source's "**10:00**", so the selection
    // text alone can't be matched against the message; its row has to name it.
    await s.mockMouse.drag(x, y, x + 18, y, 0)
    await s.renderOnce()
    expect(s.renderer.getSelection()?.getSelectedText()).toContain("10:00 design review")
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Replying to Muse"))
    const quote = store.get().quote!
    expect(quote.id).toBe("assistant-11")
    expect(quote.role).toBe("assistant")
    // The preview names the whole message, not just the selected line.
    const preview = await frame((x) => x.includes("Morning! Three things:"))
    expect(preview).toContain("Replying to Muse: Morning! Three things:")
  })

  test("Ctrl+R opens the picker for a bottom-up drag across messages", async () => {
    const { setup: s, frame, store } = await mount()
    const f = await frame((x) => x.includes("10:00 design review") && x.includes("Sure, here's a draft"))
    const lines = f.split("\n")
    const top = lines.findIndex((l) => l.includes("10:00 design review"))
    const bottom = lines.findIndex((l) => l.includes("Sure, here's a draft"))
    await s.mockMouse.drag(lines[bottom]!.indexOf("Sure, here's a draft") + 18, bottom,
      lines[top]!.indexOf("10:00 design review"), top, 0)
    await s.renderOnce()
    const selected = s.renderer.getSelection()?.getSelectedText()
    expect(selected).toContain("10:00 design review")
    expect(selected).toContain("Sure, here's")
    s.mockInput.pressKey("r", { ctrl: true })
    expect(store.get().overlay?.kind).toBe("quote")
    expect(store.get().quote).toBeNull()
    expect(s.renderer.getSelection()?.getSelectedText()).toBe(selected)
    await frame((x) => x.includes("Quote a message"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))
    expect(store.get().quote?.id).toBe("assistant-13")
    expect(s.renderer.getSelection()).toBeNull()
  })

  test("Esc cancels a pending quote before sending", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Quote a message"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))
    s.mockInput.pressEscape()
    await frame((x) => !x.includes("Replying to Muse"))
    expect(store.get().quote).toBeNull()
    await s.mockInput.typeText("plain reply")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("plain reply"))
    const sent = fake.sent.find((r) => r.method === "send")
    expect(sent?.params?.in_reply_to).toBeUndefined()
  })

  test("Esc cancels a quote even while the slash menu is open", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressKey("r", { ctrl: true })
    await frame((x) => x.includes("Quote a message"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))
    await s.mockInput.typeText("/")
    await frame((x) => x.includes("/new"))
    s.mockInput.pressEscape()
    await frame((x) => !x.includes("Replying to Muse"))
    expect(store.get().quote).toBeNull()
  })

  test("Ctrl+Shift+Insert opens the copy picker and Enter copies the latest message", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("Sure, here's a draft"))
    let copied = ""
    ;(s.renderer as any).copyToClipboardOSC52 = (text: string) => {
      copied = text
      return true
    }
    s.mockInput.pressKey("\u001B[2~", { ctrl: true, shift: true })
    await frame((x) => x.includes("Copy text"))
    expect(store.get().overlay?.kind).toBe("copy")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Copied Muse's reply"))
    expect(copied).toContain("Sure, here's a draft")
    expect(store.get().overlay).toBeNull()
  })

  test("Ctrl+Shift+Insert copies a dragged selection with OSC 52", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("sourdough starter"))
    let copied = ""
    ;(s.renderer as any).copyToClipboardOSC52 = (text: string) => {
      copied = text
      return true
    }
    await s.mockMouse.drag(20, 9, 60, 16, 0)
    await s.renderOnce()
    expect(s.renderer.getSelection()?.getSelectedText()).toContain("sourdough")
    s.mockInput.pressKey("\u001B[2~", { ctrl: true, shift: true })
    await frame((x) => /Copied \d+ chars/.test(x))
    expect(copied).toContain("sourdough")
    expect(store.get().overlay).toBeNull()
    expect(s.renderer.getSelection()).toBeNull()
  })

  test("releasing a drag copies the selection without a keypress", async () => {
    const { setup: s, frame } = await mount()
    await frame((x) => x.includes("sourdough starter"))
    let copied = ""
    let copies = 0
    ;(s.renderer as any).copyToClipboardOSC52 = (text: string) => {
      copied = text
      copies++
      return true
    }
    await s.mockMouse.drag(20, 9, 60, 16, 0)
    await frame((x) => /Copied \d+ chars/.test(x))
    expect(copied).toContain("sourdough")
    // Exactly one clipboard write, with the final selection text:
    // intermediate drag updates must not race partial copies over it.
    expect(copies).toBe(1)
    expect(copied).toBe(s.renderer.getSelection()!.getSelectedText())
  })

  test("Ctrl+Shift+C copies the selection instead of quitting", async () => {
    const { setup: s, frame } = await mount()
    await frame((x) => x.includes("sourdough starter"))
    let copied = ""
    ;(s.renderer as any).copyToClipboardOSC52 = (text: string) => {
      copied = text
      return true
    }
    await s.mockMouse.drag(20, 9, 60, 16, 0)
    await s.renderOnce()
    copied = ""
    // Kitty keyboard CSI-u for Ctrl+Shift+C, as WezTerm sends it; plain
    // Ctrl+C is indistinguishable from it without the protocol.
    s.renderer.stdin.emit("data", Buffer.from("\u001B[99;6u"))
    await frame((x) => /Copied \d+ chars/.test(x))
    expect(copied).toContain("sourdough")
  })

  test("the copy picker follows the newest message when history loads late", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    const msgs = store.get().messages
    const latest = msgs[msgs.length - 1]!
    store.set({ messages: [] })
    let copied = ""
    ;(s.renderer as any).copyToClipboardOSC52 = (text: string) => {
      copied = text
      return true
    }
    s.mockInput.pressKey("\u001B[2~", { ctrl: true, shift: true })
    await frame((x) => x.includes("Copy text"))
    store.set({ messages: msgs })
    await frame((x) => x.includes("Sure, here's a draft"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Copied Muse's reply"))
    expect(copied).toBe(latest.text)
  })

  test("the copy picker keeps the selected message when an older page arrives", async () => {
    const { setup: s, frame, store, ctl, fake } = await mount()
    await frame((x) => x.includes("Sure, here's a draft"))
    const [older, ...recent] = store.get().messages
    const intended = recent.at(-2)!
    store.set({ messages: recent })
    let copied = ""
    s.renderer.copyToClipboardOSC52 = (text) => {
      copied = text
      return true
    }

    s.mockInput.pressKey("\u001B[2~", { ctrl: true, shift: true })
    await frame((x) => x.includes("Copy text"))
    s.mockInput.pressArrow("up")
    await frame((x) => x.includes("› You  Can you draft a quick note to Maya?"))
    await ctl.loadOlder()
    expect(fake.sent.find((r) => r.method === "history")?.params.before_seq).toBe(recent[0]!.seq)
    expect(store.get().messages[0]).toEqual(older)
    await frame((x) => x.includes("You  Morning! What's on today?"))

    s.mockInput.pressEnter()
    await frame((x) => x.includes("Copied "))
    expect(copied).toBe(intended.text)
  })

  test("the palette opens the copy picker", async () => {
    const { setup: s, frame, store } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    s.mockInput.typeText("copy")
    await frame((x) => x.includes("Copy a message"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Copy text"))
    expect(store.get().overlay?.kind).toBe("copy")
  })

  test("a terminal without OSC 52 reports the copy failure", async () => {
    const { setup: s, frame } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    ;(s.renderer as any).copyToClipboardOSC52 = () => false
    s.mockInput.pressKey("\u001B[2~", { ctrl: true, shift: true })
    await frame((x) => x.includes("Copy text"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("can't set the clipboard"))
  })

  test("the quote and copy palette actions can be used before sending the same reply", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Sure, here's a draft"))
    let copied = ""
    s.renderer.copyToClipboardOSC52 = (text) => {
      copied = text
      return true
    }

    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    await s.mockInput.typeText("quote")
    await frame((x) => x.includes("Quote a message…"))
    s.mockInput.pressEnter()
    await frame(() => store.get().overlay?.kind === "quote")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Replying to Muse"))

    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    await s.mockInput.typeText("copy")
    await frame((x) => x.includes("Copy a message…"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Copy text"))
    s.mockInput.pressArrow("up")
    await frame((x) => x.includes("› You  Can you draft a quick note to Maya?"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Copied your message") && x.includes("Replying to Muse"))
    expect(copied).toBe("Can you draft a quick note to Maya?")
    expect(store.get().quote?.id).toBe("assistant-13")

    await s.mockInput.typeText("which one?")
    s.mockInput.pressEnter()
    await frame(() => fake.sent.some((r) => r.method === "send"))
    expect(fake.sent.find((r) => r.method === "send")?.params)
      .toEqual({ account_id: "personal", text: "which one?", in_reply_to: "assistant-13" })
  })

  test("a pending approval opens the picker with every server option", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Message your Muse"))
    fake.setApprovals([{
      id: "ap-1", session_id: "s-lisbon",
      title: "Allow Muse to perform this action on your GitHub account?",
      action: "Post a GitHub issue comment",
      summary: "Muse wants to add an eyes reaction to issue 1 in the example-org/example-repo repository.",
      details: [
        { label: "Action", value: "Post a GitHub issue comment" },
        { label: "Account", value: "example-account" },
        { label: "Repository owner", value: "example-org" },
        { label: "Repository", value: "example-repo" },
        { label: "Issue", value: "1" },
        { label: "Reaction", value: "eyes" },
      ],
      expires_at_ms: Date.now() + 300000, revision: 4,
      options: [{ kind: "allow_once", label: "Allow" }, { kind: "deny", label: "Deny" }],
    }])
    await frame((x) => x.includes("Approvals"))
    await frame((x) => x.includes("Post a GitHub issue comment"))
    await frame((x) => x.includes("Repository owner") && x.includes("example-org") && x.includes("Reaction"))
    expect(store.get().overlay?.kind).toBe("approvals")
    // No option is chosen until an arrow key is pressed.
    s.mockInput.pressEnter()
    await Bun.sleep(20)
    expect(fake.sent.some((r: any) => r.method === "approval_decide")).toBe(false)
    s.mockInput.pressArrow("left")
    await Bun.sleep(20)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Denied"))
    expect(store.get().approvals).toHaveLength(0)
    expect(store.get().overlay).toBeNull()
    const call = fake.sent.find((r: any) => r.method === "approval_decide")
    expect(call?.params).toEqual({ account_id: "personal", id: "ap-1", decision: "deny", revision: 4 })
  })

  const approvalChanges: [string, (a: Approval) => Approval, (frame: string) => boolean][] = [
    ["reordered options on a new revision",
      (a) => ({ ...a, revision: 2, options: [a.options[0]!, a.options[2]!, a.options[1]!] }),
      (x) => /Deny[\s\S]+Always allow/.test(x)],
    ["a changed scope on the same revision",
      (a) => ({ ...a, options: a.options.map((o) => o.scope ? { ...o, scope: "account" } : o) }),
      (x) => x.includes("Always allow (account)")],
    ["changed details on the same revision",
      (a) => ({ ...a, details: [{ label: "Destination", value: "issue 2" }] }), (x) => x.includes("issue 2")],
  ]

  test.each(approvalChanges)("refresh with %s requires choosing again", async (scenario, change, updated) => {
    const { setup: s, frame, fake } = await mount()
    const original = approval()
    fake.setApprovals([original])
    await frame((x) => x.includes("Review this action"))
    s.mockInput.pressArrow("left")
    await frame((x) => x.includes("‹ Deny ›"))
    if (scenario.includes("scope")) {
      s.mockInput.pressArrow("left")
      await frame((x) => x.includes("‹ Always allow (site) ›"))
    }

    fake.setApprovals([change(original)])
    await frame(updated)
    s.mockInput.pressEnter()
    await s.renderOnce()
    expect(fake.sent.filter((r) => r.method === "approval_decide")).toEqual([])

    s.mockInput.pressArrow("right")
    await frame((x) => x.includes("‹ Allow once ›"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Approved"))
    expect(fake.sent.find((r) => r.method === "approval_decide")?.params)
      .toEqual({ account_id: "personal", id: original.id, decision: "allow_once", revision: change(original).revision })
  })

  test("controller rejects a stale snapshot even before the overlay repaints", async () => {
    const { ctl, store, fake, frame } = await mount()
    const original = approval()
    fake.setApprovals([original])
    await frame((x) => x.includes("Review this action"))
    const reviewed = store.get().approvals[0]!
    const refreshed = new Promise<void>((resolve) => {
      const off = ctl.bridge.on("approvals", () => { off(); resolve() })
    })
    fake.setApprovals([{ ...original, details: [{ label: "Destination", value: "issue 2" }] }])
    await refreshed
    await ctl.decideApproval(reviewed, reviewed.options[2]!)
    expect(fake.sent.filter((r) => r.method === "approval_decide")).toEqual([])
  })

  test("an 80x24 approval keeps options visible while tall details scroll", async () => {
    const { setup: s, frame, fake } = await mount(80, 24)
    fake.setApprovals([approval({
      summary: "This is a long explanation. ".repeat(10),
      details: Array.from({ length: 35 }, (_, i) => ({ label: `Parameter ${i + 1}`, value: `value ${i + 1}` })),
    })])
    await frame((x) => ["Review this action", "Allow once", "Always allow", "Deny"].every((label) => x.includes(label)))
    s.mockInput.pressKey("END")
    await frame((x) => x.includes("Parameter 35") && x.includes("Always allow"))
    s.mockInput.pressArrow("left")
    await frame((x) => x.includes("‹ Deny ›"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Denied"))
    expect(fake.sent.find((r) => r.method === "approval_decide")?.params.decision).toBe("deny")
  })

  test("resizing until choices do not fit blocks a previously visible selection", async () => {
    const { setup: s, frame, fake } = await mount(80, 24)
    fake.setApprovals([approval()])
    await frame((x) => x.includes("Review this action"))
    s.mockInput.pressArrow("left")
    await frame((x) => x.includes("‹ Deny ›"))
    s.renderer.resize(80, 12)
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Resize to show"))
    s.mockInput.pressArrow("left")
    s.mockInput.pressEnter()
    expect(fake.sent.filter((r) => r.method === "approval_decide")).toEqual([])
    s.renderer.resize(80, 24)
    await frame((x) => x.includes("Always allow"))
    s.mockInput.pressEnter()
    expect(fake.sent.filter((r) => r.method === "approval_decide")).toEqual([])
  })

  test("an approval deadline blocks Enter before the bridge clears the row", async () => {
    const { setup: s, frame, ctl, store, fake } = await mount()
    const original = approval({ expires_at_ms: Date.now() + 60_000 })
    fake.setApprovals([original])
    await frame((x) => x.includes("Review this action"))
    const reviewed = store.get().approvals[0]!
    s.mockInput.pressArrow("left")
    await frame((x) => x.includes("‹ Deny ›"))
    const dateNow = Date.now
    try {
      Date.now = () => original.expires_at_ms!
      s.mockInput.pressEnter()
      expect(fake.sent.filter((r) => r.method === "approval_decide")).toEqual([])
      await ctl.decideApproval(reviewed, reviewed.options[2]!)
      expect(fake.sent.filter((r) => r.method === "approval_decide")).toEqual([])
    } finally {
      Date.now = dateNow
    }
  })

  test("Ctrl+T starts a voice call, and Ctrl+T again hangs up", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Ctrl+K") && store.get().voiceCall === "idle")
    s.mockInput.pressKey("t", { ctrl: true })
    await frame((x) => x.includes("On call"))
    expect(store.get().voiceCall).toBe("active")
    expect(fake.sent.filter((r) => r.method === "voice_call_start")).toHaveLength(1)

    // An event for another attempt is not this call's business.
    fake.emitEvent("voice_call", { attempt_id: "v0", state: "ended", reason: "hung up" })
    await s.renderOnce()
    expect(store.get().voiceCall).toBe("active")

    s.mockInput.pressKey("t", { ctrl: true })
    // A late "active" must not pull the UI back from hanging up.
    const attempt = fake.sent.find((r) => r.method === "voice_call_start")!.params.attempt_id
    fake.emitEvent("voice_call", { attempt_id: attempt, state: "active" })
    await s.renderOnce()
    expect(store.get().voiceCall).toBe("ending")
    expect(s.captureCharFrame()).not.toContain("Hang up")
    await frame((x) => x.includes("Ctrl+K") && store.get().voiceCall === "idle")
    expect(store.get().voiceCall).toBe("idle")
    expect(fake.sent.filter((r) => r.method === "voice_call_stop")).toHaveLength(1)
  })

  test("a call that can't start says why", async () => {
    const { setup: s, frame, store } = await mount(120, 36, { voiceCallFails: true })
    await frame((x) => x.includes("Ctrl+K") && store.get().voiceCall === "idle")
    s.mockInput.pressKey("t", { ctrl: true })
    await frame((x) => x.includes("No microphone recorder found"))
    expect(store.get().voiceCall).toBe("idle")
  })

  test("a rejected hang-up returns the call to idle", async () => {
    const { setup: s, frame, store } = await mount(120, 36, { voiceStopStale: true })
    await frame((x) => x.includes("Ctrl+K") && store.get().voiceCall === "idle")
    s.mockInput.pressKey("t", { ctrl: true })
    await frame((x) => x.includes("On call"))
    s.mockInput.pressKey("t", { ctrl: true })
    await frame((x) => x.includes("Ctrl+K") && store.get().voiceCall === "idle")
    expect(store.get().voiceCall).toBe("idle")
  })

  test("a call failure reported as an event shows a toast", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Ctrl+K") && store.get().voiceCall === "idle")
    s.mockInput.pressKey("t", { ctrl: true })
    await frame((x) => x.includes("On call"))
    const attempt = fake.sent.find((r) => r.method === "voice_call_start")!.params.attempt_id
    fake.emitEvent("voice_call", { attempt_id: attempt, state: "error", message: "The call was interrupted: boom" })
    await frame((x) => x.includes("The call was interrupted: boom"))
    expect(store.get().voiceCall).toBe("idle")
  })

  test("a call failure that lost its login asks to sign in", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Ctrl+K") && store.get().voiceCall === "idle")
    s.mockInput.pressKey("t", { ctrl: true })
    await frame((x) => x.includes("On call"))
    const attempt = fake.sent.find((r) => r.method === "voice_call_start")!.params.attempt_id
    fake.emitEvent("voice_call", { attempt_id: attempt, state: "error", message: "Login expired", kind: "auth" })
    await frame((x) => x.includes("muse.ai login expired") && x.includes("Rescan Chrome profiles"))
    expect(store.get().overlay?.kind).toBe("connect")
    expect(store.get().voiceCall).toBe("idle")
  })

  test("clicking On call ends a call started with Ctrl+T", async () => {
    const { setup: s, frame, store, fake } = await mount()
    const at = (f: string, text: string) => {
      const lines = f.split("\n")
      const y = lines.findIndex((l) => l.includes(text))
      return [lines[y]!.indexOf(text) + 1, y] as const
    }
    // The aligned footer is under 100 cells, so the call hint yields
    // to the status line; Ctrl+T (and the palette) start the call.
    await frame((x) => x.includes("Ctrl+K") && store.get().voiceCall === "idle")
    s.mockInput.pressKey("t", { ctrl: true })
    const active = await frame((x) => x.includes("On call"))
    expect(fake.sent.filter((r) => r.method === "voice_call_start")).toHaveLength(1)
    await s.mockMouse.click(...at(active, "On call"))
    await frame((x) => x.includes("Ctrl+K") && store.get().voiceCall === "idle")
    expect(store.get().voiceCall).toBe("idle")
    expect(fake.sent.filter((r) => r.method === "voice_call_stop")).toHaveLength(1)
  })

  test("the palette offers Call Muse, then Hang up during a call", async () => {
    const { setup: s, frame, store, fake } = await mount()
    await frame((x) => x.includes("Ctrl+K") && store.get().voiceCall === "idle")
    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    await s.mockInput.typeText("call muse")
    await frame((x) => x.includes("Ctrl+T") && x.includes("Call Muse"))
    s.mockInput.pressEnter()
    await frame((x) => x.includes("On call"))
    expect(fake.sent.filter((r) => r.method === "voice_call_start")).toHaveLength(1)
    s.mockInput.pressKey("k", { ctrl: true })
    await frame((x) => x.includes("Command palette"))
    await s.mockInput.typeText("hang up")
    await frame((x) => x.includes("Hang up") && store.get().overlay?.kind === "palette")
    s.mockInput.pressEnter()
    await frame((x) => x.includes("Ctrl+K") && store.get().voiceCall === "idle")
    expect(store.get().voiceCall).toBe("idle")
  })
})

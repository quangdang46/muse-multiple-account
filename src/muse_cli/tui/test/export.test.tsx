import { afterEach, describe, expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { App } from "../src/app"
import { Bridge } from "../src/bridge"
import { AppContext } from "../src/context"
import { Controller } from "../src/controller"
import { parseExportArg } from "../src/export-chat"
import { orchSlashSuggestions, slashSuggestions } from "../src/slash-complete"
import { Store } from "../src/store"
import { createFakeTransport, type FakeOptions } from "./fake"

const until = async (pred: () => boolean, ms = 3000) => {
  const start = Date.now()
  while (!pred()) {
    if (Date.now() - start > ms) throw new Error("timed out")
    await Bun.sleep(5)
  }
}

async function boot(opts: FakeOptions = {}) {
  const fake = createFakeTransport(opts)
  const store = new Store()
  const ctl = new Controller(new Bridge(fake), store)
  await ctl.boot()
  const exports = () => fake.sent.filter((r: any) => r.method === "export_chat")
  return { fake, store, ctl, exports }
}

describe("parseExportArg", () => {
  test("bare, name, format, and extension inference", () => {
    expect(parseExportArg("")).toEqual({ ok: true, value: {} })
    expect(parseExportArg("  ")).toEqual({ ok: true, value: {} })
    expect(parseExportArg("report")).toEqual({ ok: true, value: { name: "report" } })
    expect(parseExportArg("--format json")).toEqual({ ok: true, value: { format: "json" } })
    expect(parseExportArg("report --format html"))
      .toEqual({ ok: true, value: { name: "report", format: "html" } })
    expect(parseExportArg("--format=md report"))
      .toEqual({ ok: true, value: { name: "report", format: "md" } })
    // Extension implies the format and is stripped, never doubled.
    expect(parseExportArg("report.json")).toEqual({ ok: true, value: { name: "report", format: "json" } })
    expect(parseExportArg("report.HTML")).toEqual({ ok: true, value: { name: "report", format: "html" } })
    expect(parseExportArg("report.md --format md"))
      .toEqual({ ok: true, value: { name: "report", format: "md" } })
    expect(parseExportArg("--format JSON")).toEqual({ ok: true, value: { format: "json" } })
  })

  test("unknown format/flag, extra args and conflicts are errors", () => {
    for (const arg of [
      "--format xml", "--format", "--format=", "--bogus", "-f json",
      "one two", "one --format md two", "--format md --format json",
      "report.json --format md", ".json",
    ]) {
      const parsed = parseExportArg(arg)
      expect(parsed.ok).toBe(false)
      if (!parsed.ok) expect(parsed.error).toContain("/export [tên] [--format md|json|html]")
    }
    const bad = parseExportArg("--format xml")
    if (!bad.ok) expect(bad.error).toContain('"xml"')
    const extra = parseExportArg("one two")
    if (!extra.ok) expect(extra.error).toContain('"two"')
  })
})

describe("/export autocomplete", () => {
  const accounts = [{ id: "personal", label: "Personal", status: "signed_in" as const }]
  const main = (text: string) => slashSuggestions(text, accounts, "personal")

  test("/export is in both slash lists with its args hint", () => {
    const row = main("/exp").find((s) => s.label === "/export")!
    expect(row.args).toBe("[tên] [--format md|json|html]")
    expect(row.insert).toBe("/export ")
    expect(row.submit).toBe(false)
    const orch = orchSlashSuggestions("/exp").find((s) => s.label === "/export")!
    expect(orch.args).toBe("[tên] [--format md|json|html]")
    expect(orch.insert).toBe("/export ")
  })

  test('"/export " suggests run-now, formats and example names', () => {
    for (const rows of [main("/export "), orchSlashSuggestions("/export ")]) {
      expect(rows.map((r) => r.label)).toEqual([
        "Export ngay", "--format md", "--format json", "--format html",
        "my-chat.md", "my-chat.json",
      ])
      // Enter on the first row runs the bare export; the rest only fill.
      expect(rows[0]).toMatchObject({ insert: "/export", submit: true })
      expect(rows[2]!.insert).toBe("/export --format json")
      expect(rows[2]!.submit).toBeUndefined()
      expect(rows[4]!.insert).toBe("/export my-chat.md")
    }
  })

  test("partial flag/format filters; a complete command closes the menu", () => {
    expect(main("/export --").map((r) => r.insert)).toEqual([
      "/export --format md", "/export --format json", "/export --format html"])
    expect(main("/export --format j").map((r) => r.insert)).toEqual(["/export --format json"])
    expect(main("/export --format=j").map((r) => r.insert)).toEqual(["/export --format json"])
    expect(main("/export report --f").map((r) => r.insert)).toContain("/export report --format html")
    expect(orchSlashSuggestions("/export --format h").map((r) => r.insert))
      .toEqual(["/export --format html"])
    // Complete: Enter runs it instead of filling a suggestion.
    expect(main("/export --format json")).toEqual([])
    expect(main("/export --format=json")).toEqual([])
    expect(main("/export report.json")).toEqual([])
    expect(main("/export report")).toEqual([])
    expect(orchSlashSuggestions("/export report --format md")).toEqual([])
    // Invalid stays out of the way; Enter toasts the parse error.
    expect(main("/export --format xml")).toEqual([])
    expect(main("/export one two")).toEqual([])
  })

  test("trailing space after a name/format offers the other half", () => {
    const afterName = main("/export report ")
    expect(afterName[0]).toMatchObject({ insert: "/export report", submit: true })
    expect(afterName.map((r) => r.insert)).toContain("/export report --format json")
    const afterFormat = main("/export --format json ")
    expect(afterFormat[0]).toMatchObject({ insert: "/export --format json", submit: true })
    expect(afterFormat.map((r) => r.insert)).toContain("/export --format json my-chat")
    // A name.ext already chose its format: no conflicting offers.
    expect(main("/export report.json ")).toEqual([])
  })
})

describe("/export in the main composer", () => {
  test("bare /export sends no name/format/session and toasts path + counts", async () => {
    const { store, ctl, exports } = await boot()
    expect(ctl.runSlash("/export")).toBe(true)
    await until(() => store.get().toasts.some((t) => t.text.startsWith("Đã export")))
    expect(exports()).toHaveLength(1)
    expect(exports()[0].params).toEqual({ account_id: "personal" })
    const toast = store.get().toasts.find((t) => t.text.startsWith("Đã export"))!
    expect(toast.level).toBe("success")
    expect(toast.text).toContain("4 message · 1 attachment")
    expect(toast.text).toContain("/home/you/Downloads/muse/exports/main-chat.md")
    expect(toast.action?.label).toContain("Mở thư mục")
  })

  test("name + extension inference reach the bridge stripped", async () => {
    const { store, ctl, exports } = await boot()
    expect(ctl.runSlash("/export report.json")).toBe(true)
    await until(() => exports().length === 1)
    expect(exports()[0].params).toEqual(
      { account_id: "personal", name: "report", format: "json" })
    await until(() => store.get().toasts.some((t) => t.text.includes("exports/report.json")))
  })

  test("parse errors toast and send nothing", async () => {
    const { store, ctl, exports } = await boot()
    for (const line of ["/export one two", "/export --format xml", "/export --bogus"]) {
      expect(ctl.runSlash(line)).toBe(true)
    }
    await Bun.sleep(30)
    expect(exports()).toHaveLength(0)
    const errors = store.get().toasts.filter((t) => t.level === "error")
    expect(errors.some((t) => t.text.includes('Thừa "two"'))).toBe(true)
    expect(errors.some((t) => t.text.includes('"xml"'))).toBe(true)
  })

  test("progress toast stays while exporting; a second /export is refused", async () => {
    const { store, ctl, exports } = await boot({ methodDelayMs: { export_chat: 250 } })
    const first = ctl.exportChat("--format html")
    // The notice is up synchronously, before the bridge answers.
    expect(store.get().toasts.some((t) => t.text === "Đang export chat…")).toBe(true)
    expect(await ctl.exportChat("")).toBe(false)
    expect(store.get().toasts.some((t) => t.text.includes("Đang export chat này rồi"))).toBe(true)
    expect(await first).toBe(true)
    expect(exports()).toHaveLength(1)
    // Progress was rewritten in place, not stacked.
    expect(store.get().toasts.some((t) => t.text === "Đang export chat…")).toBe(false)
    expect(store.get().toasts.some((t) => t.text.includes("exports/main-chat.html"))).toBe(true)
  })

  test("bridge export progress logs fold into the progress toast", async () => {
    const { fake, store, ctl } = await boot({ methodDelayMs: { export_chat: 250 } })
    const run = ctl.exportChat("")
    fake.emitEvent("log", { account_id: "personal", level: "info", text: "Exporting main chat…" })
    fake.emitEvent("log", { account_id: "personal", level: "info", text: "Exporting… 1500 messages so far" })
    await until(() => store.get().toasts.some((t) => t.text.includes("đã lấy 1500 message")))
    expect(store.get().toasts.some((t) => t.text.startsWith("Exporting"))).toBe(false)
    expect(await run).toBe(true)
    expect(store.get().toasts.some((t) => t.text.startsWith("Đã export"))).toBe(true)
  })

  test("bridge failure toasts the reason", async () => {
    const { store, ctl } = await boot({ exportFails: "disk full writing export" })
    expect(await ctl.exportChat("report")).toBe(false)
    const toast = store.get().toasts.find((t) => t.text.startsWith("Export thất bại"))!
    expect(toast.level).toBe("error")
    expect(toast.text).toContain("disk full writing export")
    expect(toast.action).toBeUndefined()
  })

  test("the result action opens the containing folder via the system opener", async () => {
    const { store, ctl } = await boot()
    expect(await ctl.exportChat("report")).toBe(true)
    const toast = store.get().toasts.find((t) => t.text.startsWith("Đã export"))!
    const calls: string[][] = []
    const real = Bun.spawn
    ;(Bun as any).spawn = (cmd: string[]) => { calls.push(cmd); return {} as any }
    try {
      toast.action!.run()
      ctl.openPath("https://example.com/exports")
      ctl.openPath("relative/exports")
    } finally {
      ;(Bun as any).spawn = real
    }
    expect(calls).toHaveLength(1)
    expect(calls[0]!.at(-1)).toBe("/home/you/Downloads/muse/exports")
    expect(store.get().toasts.some((t) => t.text.includes("Đã mở thư mục"))).toBe(true)
  })
})

describe("/export in the orchestrator composer", () => {
  test("exports the orchestrator account's pinned session, not the focused chat", async () => {
    const { store, ctl, exports } = await boot()
    await ctl.switchAccount("work")
    ctl.go("orchestrator")
    await until(() => store.get().orchChat.data?.session_id === "s-orch")
    await ctl.orchChatSend("/export --format html orch-name")
    expect(exports()).toHaveLength(1)
    expect(exports()[0].params).toEqual({
      account_id: "personal", name: "orch-name", format: "html", session_id: "s-orch",
    })
    const toast = store.get().toasts.find((t) => t.text.startsWith("Đã export"))!
    expect(toast.text).toContain("2 message · 0 attachment")
    expect(toast.text).toContain("exports/orch-name.html")
    // The transcript keeps a record after the toast fades.
    expect(store.get().orchChatLocal.some((l) =>
      l.role === "system" && l.text.includes("exports/orch-name.html"))).toBe(true)
  })

  test("orchestrator parse error toasts and sends nothing", async () => {
    const { store, ctl, exports } = await boot()
    ctl.go("orchestrator")
    await until(() => store.get().orchChat.data?.session_id === "s-orch")
    await ctl.orchChatSend("/export --format xml")
    expect(exports()).toHaveLength(0)
    expect(store.get().toasts.some((t) =>
      t.level === "error" && t.text.includes('"xml"'))).toBe(true)
  })
})

describe("/export rendering", () => {
  let setup: Awaited<ReturnType<typeof testRender>> | null = null
  afterEach(() => {
    setup?.renderer.destroy()
    setup = null
  })

  test("autocomplete menu and result toast render in the real app", async () => {
    const fake = createFakeTransport({ streamMs: 2 })
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    setup = await testRender(
      <AppContext.Provider value={{ ctl, store }}>
        <App />
      </AppContext.Provider>,
      { width: 144, height: 40, exitOnCtrlC: false },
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
    await frame((x) => x.includes("Message your Muse"))
    await setup.mockInput.typeText("/export ")
    const menu = await frame((x) => x.includes("--format json") && x.includes("my-chat.md"))
    expect(menu).toContain("Export ngay")
    expect(menu).toContain("--format html")
    // Enter on "Export ngay" runs the bare export.
    setup.mockInput.pressEnter()
    const done = await frame((x) => x.includes("Đã export") && x.includes("Mở thư mục"))
    expect(done).toContain("4 message")
    expect(done).toContain("main-chat.md")
    expect(fake.sent.filter((r: any) => r.method === "export_chat")).toHaveLength(1)
  })
})

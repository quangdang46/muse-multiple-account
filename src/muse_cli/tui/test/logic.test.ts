import { describe, expect, test } from "bun:test"
import { SPINNER_FRAMES, accountActivity, accountStatusCompact, accountStatusLabel, accountsStatusSummary, accountsStatusSummaryCompact, spinnerFrame, workingDuration } from "../src/account-status"
import { Bridge, BridgeError, type Transport } from "../src/bridge"
import { Controller, chromeSyncText, countUnread, usageBackoffMs } from "../src/controller"
import { accountPill, ago, cadence, clock, cookieExpiry, fileName, fuzzyScore, meterBar, parseDate, plural, truncate, truncateTitle, usageBadge, usageDetail, usageErrorShort, usageLevel, usageSummary, when, whenAgo, zone } from "../src/format"
import { goalDetail, ideaDetail, runOutcome, runPreview, sortTasks, taskName } from "../src/components/Panels"
import { attachmentFromBytes } from "../src/attach"
import { recallList } from "../src/components/Composer"
import { buildRows } from "../src/components/Transcript"
import { HELP, paletteCommands } from "../src/components/Overlays"
import { Store, mergeMessages } from "../src/store"
import { createFakeTransport } from "./fake"
import { fitStatusSegments, footerHints, resetIn, statusLineText, statusSegments, usageStale } from "../src/status-line"

function pipe() {
  const lines: ((l: string) => void)[] = []
  const closes: ((c: number | null) => void)[] = []
  const sent: string[] = []
  const t: Transport = {
    send: (l) => sent.push(l),
    onLine: (cb) => lines.push(cb),
    onClose: (cb) => closes.push(cb),
    close: () => {},
  }
  return { t, sent, push: (o: unknown) => lines.forEach((cb) => cb(JSON.stringify(o))), end: (c: number) => closes.forEach((cb) => cb(c)) }
}

const until = async (pred: () => boolean, ms = 2000) => {
  const start = Date.now()
  while (!pred()) {
    if (Date.now() - start > ms) throw new Error("timed out")
    await Bun.sleep(5)
  }
}

describe("Bridge", () => {
  test("matches responses to requests by id", async () => {
    const p = pipe()
    const b = new Bridge(p.t)
    const a = b.request("ping")
    const c = b.request("sessions", { archived: false })
    const [ra, rc] = p.sent.map((l) => JSON.parse(l))
    expect(ra.method).toBe("ping")
    expect(rc.params).toEqual({ archived: false })
    p.push({ id: rc.id, result: { sessions: [] } })
    p.push({ id: ra.id, result: { pong: true } })
    expect(await a).toEqual({ pong: true })
    expect(await c).toEqual({ sessions: [] })
  })

  test("turns error responses into BridgeError with kind and status", async () => {
    const p = pipe()
    const b = new Bridge(p.t)
    const r = b.request("open", { session_id: "x", title: "x" })
    p.push({ id: JSON.parse(p.sent[0]!).id, error: { kind: "not_found", message: "session not found", status: 404 } })
    const e = await r.catch((x) => x)
    expect(e).toBeInstanceOf(BridgeError)
    expect(e.kind).toBe("not_found")
    expect(e.status).toBe(404)
  })

  test("delivers events and ignores junk lines", () => {
    const p = pipe()
    const b = new Bridge(p.t)
    const seen: any[] = []
    b.on("connection", (d) => seen.push(d))
    p.push({ event: "connection", data: { state: "online" } })
    for (const cb of [] as any[]) cb()
    ;(p as any).push("not json")
    expect(seen).toEqual([{ state: "online" }])
  })

  test("rejects pending requests when the bridge exits", async () => {
    const p = pipe()
    const b = new Bridge(p.t)
    let exit: any
    b.on("exit", (d) => (exit = d))
    const r = b.request("connect")
    p.end(1)
    const e = await r.catch((x) => x)
    expect(e.kind).toBe("bridge")
    expect(exit).toEqual({ code: 1, reason: "crashed" })
    expect((await b.request("ping").catch((x) => x)).kind).toBe("bridge")
  })

  test("times out a request that never answers", async () => {
    const p = pipe()
    const b = new Bridge(p.t)
    const e = await b.request("ping", {}, 20).catch((x) => x)
    expect(e.kind).toBe("timeout")
  })
})

describe("Controller", () => {
  test("a timed-out call start keeps its attempt when the first stop also times out", async () => {
    const p = pipe()
    const store = new Store()
    const ctl = new Controller(new Bridge(p.t), store)
    const starting = ctl.startVoiceCall()
    const start = JSON.parse(p.sent[0]!)
    p.push({ id: start.id, error: { kind: "timeout", message: "start timed out" } })
    await starting
    const stop = JSON.parse(p.sent[1]!)
    expect(stop.method).toBe("voice_call_stop")
    expect(stop.params).toEqual(start.params)
    p.push({ id: stop.id, error: { kind: "timeout", message: "stop timed out" } })
    await until(() => store.get().voiceCall === "connecting")

    const stopping = ctl.stopVoiceCall()
    const retry = JSON.parse(p.sent[2]!)
    expect(retry.method).toBe("voice_call_stop")
    expect(retry.params).toEqual(start.params)
    p.push({ id: retry.id, result: { stopping: false } })
    await stopping
    expect(store.get().voiceCall).toBe("idle")
  })

  test("boots into the last chat with its history", async () => {
    const store = new Store()
    const ctl = new Controller(new Bridge(createFakeTransport()), store)
    await ctl.boot()
    const s = store.get()
    expect(s.phase).toBe("ready")
    expect(s.demo).toBe(true)
    expect(s.messages.map((m) => m.seq)).toEqual([10, 11, 12, 13])
    await until(() => store.get().sessions.status === "ready")
    expect(store.get().sessions.data!.length).toBe(3)
  })

  test("auth failure shows the sign-in screen when Chrome has no login", async () => {
    const store = new Store()
    const ctl = new Controller(new Bridge(createFakeTransport({ authFails: true, chromeImport: false })), store)
    await ctl.boot()
    expect(store.get().phase).toBe("auth")
    await ctl.syncChromeAccounts()
    expect(store.get().phase).toBe("auth")
    expect(store.get().toasts.some((t) => t.text.includes("No new muse.ai logins"))).toBe(true)
  })

  test("boot auto-imports accounts signed in in Chrome profiles", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    // Auto-sync runs in the background after boot; Research appears + toasts.
    await until(() => store.get().accounts.some((a) => a.id === "research"))
    expect(fake.sent.some((r: any) => r.method === "accounts_sync_chrome")).toBe(true)
    await until(() => store.get().toasts.some((t) => t.text.includes("Imported 1")))
    // accounts_updated from a background import refreshes + toasts once.
    fake.emitEvent("accounts_updated", { summary: { imported: [],
      updated: [{ id: "personal", label: "Personal" }, { id: "work", label: "Work" }],
      skipped: [{ browser: "chrome", profile: "Profile 9", reason: "expired" }] } })
    await until(() => store.get().toasts.some((t) => t.text.includes("updated 2")))
  })

  test("accounts switch state, background events badge, approvals aggregate", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await until(() => store.get().accounts.some((a) => a.id === "research"))
    expect(store.get().accounts.map((a) => a.id)).toEqual(["personal", "work", "research"])
    expect(store.get().activeAccountId).toBe("personal")

    await ctl.switchAccount("work")
    await until(() => store.get().sessions.status === "ready")
    expect(store.get().activeAccountId).toBe("work")
    expect(store.get().messages.map((m) => m.seq)).toEqual([210, 211])
    expect(store.get().sessions.data!.map((x) => x.title)).toContain("Sprint board")

    const before = store.get().accounts.find((a) => a.id === "personal")!.unread ?? 0
    fake.emitEvent("message", { account_id: "personal", session_id: null, message: {
      seq: 999, id: "assistant-999", role: "assistant", text: "background reply",
      at_ms: Date.now(), final: true, push: false, files: [] } })
    await until(() => (store.get().accounts.find((a) => a.id === "personal")!.unread ?? 0) === before + 1)
    expect(store.get().activeAccountId).toBe("work")
    expect(store.get().messages.map((m) => m.seq)).toEqual([210, 211])
    expect(store.get().toasts.some((t) => t.text.includes("Personal replied"))).toBe(true)

    await ctl.send("hello work")
    const send = fake.sent.find((r: any) => r.method === "send")
    expect(send.params.account_id).toBe("work")

    fake.setApprovals([{ id: "ap-work", session_id: null, title: "Post?", action: "Post to GitHub",
      summary: "", details: [], expires_at_ms: null, revision: 1,
      options: [{ kind: "allow_once", label: "Allow" }, { kind: "deny", label: "Deny" }] }], "work")
    fake.setApprovals([{ id: "ap-personal", session_id: null, title: "Mail?", action: "Send mail",
      summary: "", details: [], expires_at_ms: null, revision: 1,
      options: [{ kind: "allow_once", label: "Allow" }, { kind: "deny", label: "Deny" }] }], "personal")
    await until(() => store.get().approvals.length === 2)
    const personalApproval = store.get().approvals.find((a) => a.id === "ap-personal")!
    expect(personalApproval.account_label).toBe("Personal")
    await ctl.decideApproval(personalApproval, personalApproval.options[0]!)
    const decide = fake.sent.find((r: any) => r.method === "approval_decide")
    expect(decide.params.account_id).toBe("personal")

    expect(ctl.runSlash("/account 1")).toBe(true)
    await until(() => store.get().activeAccountId === "personal")
    await until(() => store.get().messages.some((m) => m.seq === 13))
  })

  test("switching back renders the snapshot instantly, background reply included", async () => {
    const fake = createFakeTransport({ methodDelayMs: { connect: 250, open: 250 } })
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await ctl.switchAccount("work")
    expect(store.get().messages.map((m) => m.seq)).toEqual([210, 211])

    fake.emitEvent("message", { account_id: "personal", session_id: null, message: {
      seq: 999, id: "assistant-999", role: "assistant", text: "background reply",
      at_ms: Date.now(), final: true, push: false, files: [] } })
    await Bun.sleep(10)

    const switching = ctl.switchAccount("personal")
    await Bun.sleep(20)  // connect/open still in flight (250 ms each)
    expect(store.get().activeAccountId).toBe("personal")
    expect(store.get().historyLoading).toBe(false)
    expect(store.get().messages.map((m) => m.seq)).toContain(13)
    expect(store.get().messages.map((m) => m.seq)).toContain(999)
    await switching
    // Background refresh merged without blanking the transcript.
    await until(() => store.get().messages.some((m) => m.seq === 999))
    expect(store.get().messages.length).toBeGreaterThan(0)
  })

  test("first switch to an account shows loading, UI stays interactive", async () => {
    const fake = createFakeTransport({ methodDelayMs: { connect: 200, open: 200 } })
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    const switching = ctl.switchAccount("work")
    await Bun.sleep(20)
    expect(store.get().activeAccountId).toBe("work")
    expect(store.get().phase).toBe("ready")
    expect(store.get().historyLoading).toBe(true)
    expect(store.get().messages).toEqual([])
    expect(store.get().focus).toBe("composer")
    await switching
    expect(store.get().historyLoading).toBe(false)
    expect(store.get().messages.map((m) => m.seq)).toEqual([210, 211])
  })

  test("usage loads per account, refreshes on switch, errors stay quiet", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    const row = (id: string) => store.get().accounts.find((a) => a.id === id)!
    await until(() => row("personal").usage?.percent_used === 28 && row("work").usage !== undefined)
    expect(row("work").usage?.percent_used).toBeNull()
    expect(usageBadge(row("personal").usage)).toBe("28%")
    expect(usageBadge(row("work").usage)).toBe("∞")
    expect(usageLevel({ percent_used: 86 })).toBe("warn")
    expect(usageLevel({ percent_used: 97 })).toBe("crit")
    expect(usageDetail(row("personal"))).toContain("42k extra tokens left")

    const before = fake.sent.filter((r: any) => r.method === "account_usage" && r.params.account_id === "work").length
    await ctl.switchAccount("work")
    await until(() => fake.sent.filter((r: any) => r.method === "account_usage" && r.params.account_id === "work").length > before)
    await until(() => row("work").usage?.plan === "Team")

    await ctl.showUsage("personal")
    const overlay = store.get().overlay
    expect(overlay?.kind).toBe("detail")
    if (overlay?.kind === "detail") {
      expect(overlay.title).toBe("Personal usage")
      expect(String(overlay.body)).toContain("28%")
    }
  })

  test("status line segments: quota levels, unlimited, stale, reset, fitting", () => {
    const now = 1_800_000_000_000
    const base: any = { id: "a", label: "Trading Age", alias: "ta", status: "signed_in",
      connection: "online", auto_approve: "all", unread: 0, approvals: 0 }
    const mk = (pct: number | null, extra: any = {}) => ({ ...base,
      usage: { plan: "Plus", percent_used: pct,
        resets_at: now / 1000 + 2 * 86400 + 4 * 3600, checked_at: now / 1000, ...extra } })
    const others: any[] = [{ ...base, id: "b", label: "Work", unread: 3, pending_approvals: 1 }]
    const line = (acct: any, budget = 200) =>
      statusLineText(fitStatusSegments(statusSegments(acct, [acct, ...others], null, now), budget))
    // Account segment is just the @alias; the label lives elsewhere.
    expect(line(mk(28))).toContain("@ta")
    expect(line(mk(28))).not.toContain("Trading Age")
    expect(line({ ...mk(28), alias: null })).toContain("Trading Age")
    // Quota bar is 4 cells.
    expect(line(mk(28))).toContain("█░░░ 28%")
    expect(line(mk(28))).toContain("reset 2d 4h")
    expect(line(mk(28))).toContain("Plus")
    expect(line(mk(28))).toContain("aa:all")
    expect(line(mk(28))).toContain("⚠1")
    expect(line(mk(28))).toContain("✉3")
    expect(statusSegments(mk(86), [], null, now).find((x) => x.key === "quota")!.level).toBe("warn")
    expect(statusSegments(mk(97), [], null, now).find((x) => x.key === "quota")!.level).toBe("crit")
    expect(line(mk(null))).toContain("∞ unlimited")
    // Not loaded / unknown quota is not unlimited, and loading reads
    // differently from a failed refresh (which names the retry key).
    expect(line({ ...base })).toContain("quota …")
    expect(line({ ...base })).not.toContain("unlimited")
    expect(statusSegments({ ...base }, [], null, now).find((x) => x.key === "quota")!.quotaState).toBe("loading")
    expect(line({ ...base, usage_error: "boom" })).toContain("quota ! Ctrl+U")
    expect(statusSegments({ ...base, usage_error: "boom" }, [], null, now)
      .find((x) => x.key === "quota")!.quotaState).toBe("error")
    // Plan known + quota_known false is a settled fallback, not
    // loading: plan segment stays, quota names the retry key.
    expect(line(mk(null, { quota_known: false }))).toContain("quota ! Ctrl+U")
    expect(line(mk(null, { quota_known: false }))).toContain("Plus")
    expect(line(mk(null, { quota_known: false }))).not.toContain("quota …")
    expect(line({ ...mk(null, { quota_known: false }), usage_error: "quota unknown" }))
      .toContain("quota ! Ctrl+U")
    expect(statusSegments(mk(28), [], null, now).find((x) => x.key === "quota")!.quotaState).toBe("known")
    // Genuine long work shows its real duration, uncapped.
    const long = { ...mk(28), working: true, working_since: now - (3 * 60 + 5) * 60_000 }
    expect(line(long)).toContain("working 3h05m")
    const ancient = { ...mk(28), working: true, working_since: now - 3 * 86400_000 }
    expect(line(ancient)).toContain("working 72h00m")
    // Stale: failed refresh keeps the old number, marked stale.
    const stale = { ...mk(42), usage_error: "boom" }
    expect(usageStale(stale, now)).toBe(true)
    expect(line(stale)).toContain("42% stale")
    expect(usageStale(mk(42, { checked_at: now / 1000 - 3600 }), now)).toBe(true)
    expect(resetIn(now / 1000 + 45 * 60, now)).toBe("45m")
    expect(resetIn(now / 1000 - 60, now)).toBe("")
    // Narrow: non-core drops first (aa, plan, unread, approvals),
    // keeping account, the full quota bar, working state and reset.
    const working = { ...mk(86), working: true, working_since: now - 120_000 }
    expect(line(working, 45)).toBe("@ta · ███░ 86% · ⠋ working 2m · reset 2d 4h")
    expect(line(working, 34)).toBe("███░ 86% · ⠋ working 2m · ↻2d4h")
    // Narrower still: core segments shorten (reset, activity, quota)
    // before any of them drops.
    expect(line(working, 25)).toBe("███░ 86% · ⠋2m · ↻2d4h")
    expect(line(working, 17)).toBe("86% · ⠋2m · ↻2d4h")
    expect(line(working, 9)).toBe("86% · ⠋2m")
  })

  test("footer hints yield before the status line at 80/100/120 cols", () => {
    const now = 1_800_000_000_000
    const base: any = { id: "a", label: "openrecord", alias: "openreco", status: "signed_in",
      connection: "online", auto_approve: "off", unread: 0, approvals: 0,
      working: true, working_since: now - (3 * 60 + 5) * 60_000,
      usage: { plan: "Plus", percent_used: 86,
        resets_at: now / 1000 + 2 * 86400 + 4 * 3600, checked_at: now / 1000 } }
    const others: any[] = [{ ...base, id: "b", label: "Work", unread: 3, pending_approvals: 1 }]
    const hintsAt = (w: number) => footerHints(w, {
      showStatus: true, chat: true, callActive: false, callText: "",
      approvals: 0, tabAvailable: true, tabLabelText: "Chats", gap: 2 })
    const lineAt = (w: number) => statusLineText(fitStatusSegments(
      statusSegments(base, [base, ...others], null, now), hintsAt(w).budget))
    // 80: no call/Tab hints, bare Ctrl+K/F1 keys; status keeps core.
    expect(hintsAt(80).showCall).toBe(false)
    expect(hintsAt(80).showTab).toBe(false)
    expect(hintsAt(80).paletteLabel).toBe("")
    expect(hintsAt(80).f1Label).toBe(false)
    expect(lineAt(80)).toContain("@openreco")
    expect(lineAt(80)).toContain("███░ 86%")
    expect(lineAt(80)).toContain("working 3h05m")
    expect(lineAt(80)).toContain("reset 2d 4h")
    // 100: phone icon only, Tab key only, still no hint labels.
    expect(hintsAt(100).showCall).toBe(true)
    expect(hintsAt(100).callText).toBe("📞")
    expect(hintsAt(100).showTab).toBe(true)
    expect(hintsAt(100).tabLabel).toBe(false)
    expect(hintsAt(100).paletteLabel).toBe("")
    expect(lineAt(100)).toContain("███░ 86%")
    expect(lineAt(100)).toContain("working 3h05m")
    expect(lineAt(100)).toContain("reset 2d 4h")
    // 120: same compact hints, room for the whole status line.
    expect(hintsAt(120).callText).toBe("📞")
    expect(lineAt(120)).toContain("@openreco")
    expect(lineAt(120)).toContain("aa:off")
    // Labels return only at ~130+.
    expect(hintsAt(130).callText).toBe("📞 Call Muse")
    expect(hintsAt(130).paletteLabel).toBe("Palette")
    expect(hintsAt(130).f1Label).toBe(true)
    expect(hintsAt(150).paletteLabel).toBe("Command palette")
    // Every budget actually fits its fitted line.
    for (const w of [60, 80, 100, 120, 130, 150]) {
      expect(Bun.stringWidth(lineAt(w))).toBeLessThanOrEqual(hintsAt(w).budget)
    }
  })

  test("unknown quota records an error; retryUsage force-refreshes it", async () => {
    const usageOpts: Record<string, { usage: any; error: string | null }> = {
      personal: { usage: { plan: "Plus", percent_used: null, quota_known: false }, error: null },
    }
    const fake = createFakeTransport({ usage: usageOpts, chromeImport: false })
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    const errors: string[] = []
    const origError = console.error
    console.error = (...args: any[]) => errors.push(args.join(" "))
    try {
      await ctl.boot()
      const row = () => store.get().accounts.find((a) => a.id === "personal")!
      // quota_known false with no bridge error still lands an error
      // state (and a tui.log line), not endless loading.
      await until(() => row().usage_error === "quota unknown")
      expect(errors.some((e) => e.includes("personal") && e.includes("quota unknown"))).toBe(true)
      expect(ctl.usageTimeoutMs).toBe(50_000)
      // The request itself carries the 50 s deadline.
      const timeouts: number[] = []
      const bridge = (ctl as any).bridge
      const origRequest = bridge.request.bind(bridge)
      bridge.request = (method: string, params: any, timeoutMs?: number) => {
        if (method === "account_usage") timeouts.push(timeoutMs ?? -1)
        return origRequest(method, params, timeoutMs)
      }
      usageOpts.personal = { usage: { plan: "Plus", percent_used: 41, quota_known: true,
        checked_at: Math.floor(Date.now() / 1000) }, error: null }
      await ctl.retryUsage("personal")
      expect(timeouts).toEqual([50_000])
      expect(row().usage?.percent_used).toBe(41)
      expect(row().usage_error).toBeNull()
      expect(store.get().toasts.some((t) => t.text === "Quota updated")).toBe(true)
    } finally {
      console.error = origError
    }
  })

  test("quota error short reason by stage/code; detail fallback keeps plan/identity", () => {
    const now = 1_800_000_000_000
    const base: any = { id: "a", label: "RE game", alias: "re", status: "signed_in",
      connection: "online", auto_approve: "all", unread: 0, approvals: 0,
      identity_name: "RE Muse", login_email: "re@example.com",
      usage: { plan: "Plus", percent_used: null, quota_known: false } }
    const seg = (extra: any) => statusSegments({ ...base, ...extra }, [], null, now)
      .find((x) => x.key === "quota")!
    const hash = { usage_error: "route hash conflict", usage_error_code: "hash_mismatch",
      usage_error_status: 409, usage_error_stage: "hash",
      usage_error_reason: "route hash changed",
      usage_error_diagnostics: { attempt: 2, hash_prefix: "ab12", token: "should-not-show" } }
    expect(usageErrorShort({ ...base, ...hash })).toBe("409 hash")
    expect(seg(hash).text).toBe("quota ! 409 hash · Ctrl+U")
    expect(seg(hash).quotaState).toBe("error")
    // Fitting: reason survives without the Ctrl+U hint, then bare.
    expect(statusLineText(fitStatusSegments([seg(hash)], 16))).toBe("quota ! 409 hash")
    expect(statusLineText(fitStatusSegments([seg(hash)], 8))).toBe("quota !")
    expect(seg({ usage_error_stage: "auth", usage_error_status: 401 }).text)
      .toBe("quota ! auth · Ctrl+U")
    expect(seg({ usage_error_stage: "parse", usage_error_code: "usage_parse_error" }).text)
      .toBe("quota ! parse · Ctrl+U")
    expect(seg({ usage_error_stage: "timeout" }).text).toBe("quota ! timeout · Ctrl+U")
    expect(seg({ usage_error_status: 429 }).text).toBe("quota ! 429 rate · Ctrl+U")
    expect(seg({ usage_error_stage: "gateway", usage_error_status: 503 }).text)
      .toBe("quota ! 503 gateway · Ctrl+U")
    expect(seg({ usage_error: "quota unknown" }).text).toBe("quota ! Ctrl+U")
    // The bridge's real stage/code vocabulary (cookies/http/
    // discovery/parse/quota): stale action hash, missing login,
    // discovery timeout, and quota_unknown's 200 is not a reason.
    expect(seg({ usage_error_code: "stale_action_id", usage_error_stage: "http",
      usage_error_status: 409 }).text).toBe("quota ! 409 hash · Ctrl+U")
    expect(seg({ usage_error_code: "missing_hatch_sess",
      usage_error_stage: "cookies" }).text).toBe("quota ! auth · Ctrl+U")
    expect(seg({ usage_error_code: "discovery_timeout",
      usage_error_stage: "discovery" }).text).toBe("quota ! timeout · Ctrl+U")
    expect(seg({ usage_error_code: "quota_unknown", usage_error_stage: "quota",
      usage_error_status: 200,
      usage_error_reason: "quota unknown in usage response" }).text)
      .toBe("quota ! Ctrl+U")
    expect(seg({ usage_error_code: "response_unreadable",
      usage_error_stage: "parse", usage_error_status: 200 }).text)
      .toBe("quota ! parse · Ctrl+U")
    // Plan fallback in summary + detail: unavailable + reason +
    // next step + safe diagnostics, never loading, never secrets.
    expect(usageSummary(base.usage)).toBe("Plus · quota unavailable")
    const detail = usageDetail({ ...base, ...hash })
    expect(detail).toContain("**Plan:** Plus")
    expect(detail).toContain("RE Muse")
    expect(detail).toContain("re@example.com")
    expect(detail).toContain("**Quota:** unavailable")
    expect(detail).toContain("409")
    expect(detail).toContain("force rediscover")
    expect(detail).toContain("stage=hash")
    expect(detail).toContain("attempt=2")
    expect(detail).not.toContain("should-not-show")
    expect(detail).not.toContain("loading")
    expect(detail).not.toContain("not loaded yet")
    // A known stale number is kept, failure noted under it.
    const stale = usageDetail({ ...base, ...hash,
      usage: { plan: "Plus", percent_used: 42, quota_known: true } })
    expect(stale).toContain("42%")
    expect(stale).toContain("stale")
    expect(stale).not.toContain("**Quota:** unavailable")
  })

  test("quota diagnostics patch, regular refresh never forces, Ctrl+U retry forces rediscover", async () => {
    const usageOpts: Record<string, any> = {
      personal: { usage: { plan: "Plus", percent_used: null, quota_known: false },
        error: "route hash conflict", error_code: "hash_mismatch",
        error_status: 409, error_stage: "hash",
        error_reason: "route hash changed",
        diagnostics: { attempt: 1, hash_prefix: "ab12", cookie: "should-not-log" } },
    }
    const fake = createFakeTransport({ usage: usageOpts, chromeImport: false })
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    const errors: string[] = []
    const origError = console.error
    console.error = (...args: any[]) => errors.push(args.join(" "))
    try {
      await ctl.boot()
      const row = () => store.get().accounts.find((a) => a.id === "personal")!
      await until(() => row().usage_error_stage === "hash")
      // Plan survives alongside the structured error fields.
      expect(row().usage?.plan).toBe("Plus")
      expect(row().usage_error).toBe("route hash conflict")
      expect(row().usage_error_code).toBe("hash_mismatch")
      expect(row().usage_error_status).toBe(409)
      expect(row().usage_error_reason).toBe("route hash changed")
      expect(row().usage_error_diagnostics).toEqual(
        { attempt: 1, hash_prefix: "ab12", cookie: "should-not-log" })
      // tui.log line carries stage/code/status/reason, no secrets.
      const log = errors.find((e) => e.includes("personal"))!
      expect(log).toContain("stage=hash")
      expect(log).toContain("code=hash_mismatch")
      expect(log).toContain("status=409")
      expect(log).toContain("route hash changed")
      expect(log).not.toContain("should-not-log")
      // No toast loop from a background failure.
      expect(store.get().toasts.some((t) => t.text.includes("usage"))).toBe(false)
      const sent = () => fake.sent.filter((r: any) =>
        r.method === "account_usage" && r.params.account_id === "personal")
      expect(sent().every((r: any) => !("force_rediscover" in r.params))).toBe(true)
      // Regular refresh + post-turn schedule inside backoff: skipped,
      // not pulled earlier.
      const before = sent().length
      await ctl.refreshUsage(["personal"])
      ctl.scheduleUsageRefresh("personal", 10)
      await new Promise((r) => setTimeout(r, 60))
      expect(sent().length).toBe(before)
      // Ctrl+U path bypasses backoff/throttle and forces rediscovery.
      usageOpts.personal = { usage: { plan: "Plus", percent_used: 41,
        quota_known: true, checked_at: Math.floor(Date.now() / 1000) }, error: null }
      await ctl.retryUsage("personal")
      expect(sent().at(-1).params).toEqual(
        { account_id: "personal", force_rediscover: true })
      expect(row().usage?.percent_used).toBe(41)
      expect(row().usage_error).toBeNull()
      expect(row().usage_error_code).toBeNull()
      expect(row().usage_error_stage).toBeNull()
      expect(row().usage_error_diagnostics).toBeNull()
      // A later plan-only failure keeps the known number (stale).
      usageOpts.personal = { usage: { plan: "Pro", percent_used: null,
          quota_known: false },
        error: "timed out", error_stage: "timeout", error_reason: "timed out" }
      await ctl.refreshUsage(["personal"])
      expect(row().usage?.percent_used).toBe(41)
      expect(row().usage?.plan).toBe("Pro")
      expect(row().usage_error_stage).toBe("timeout")
    } finally {
      console.error = origError
      ctl.dispose()
    }
  })

  test("same-code quota failure backs off longer and logs less; new code resets", async () => {
    expect(usageBackoffMs(1)).toBe(30_000)
    expect(usageBackoffMs(2)).toBe(120_000)
    expect(usageBackoffMs(3)).toBe(240_000)
    expect(usageBackoffMs(9)).toBe(900_000)
    const usageOpts: Record<string, any> = {
      personal: { usage: { plan: "Plus", percent_used: null, quota_known: false },
        error: "route hash conflict", error_code: "hash_mismatch",
        error_status: 409, error_stage: "hash", error_reason: "route hash changed" },
    }
    const fake = createFakeTransport({ usage: usageOpts, chromeImport: false })
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    const errors: string[] = []
    const origError = console.error
    console.error = (...args: any[]) => errors.push(args.join(" "))
    try {
      await ctl.boot()
      const row = () => store.get().accounts.find((a) => a.id === "personal")!
      await until(() => row().usage_error_stage === "hash")
      const personalLogs = () => errors.filter((e) => e.includes("account personal"))
      expect(personalLogs().length).toBe(1)
      // Simulate backoff expiry twice with the identical failure:
      // second repeat is silent in the log and backs off >= 2m.
      for (let i = 0; i < 2; i++) {
        ;(ctl as any).usageBackoffUntil.delete("personal")
        await ctl.refreshUsage(["personal"])
      }
      expect(personalLogs().length).toBe(2) // streak 3 milestone only
      expect(personalLogs().at(-1)).toContain("repeat 3")
      const untilMs = (ctl as any).usageBackoffUntil.get("personal") - Date.now()
      expect(untilMs).toBeGreaterThan(usageBackoffMs(3) - 5_000)
      expect(store.get().toasts.some((t) => t.text.includes("usage"))).toBe(false)
      // A different failure signature restarts the short backoff.
      usageOpts.personal = { usage: null, error: "session expired",
        error_code: "unauthorized", error_status: 401,
        error_stage: "auth", error_reason: "session expired" }
      ;(ctl as any).usageBackoffUntil.delete("personal")
      await ctl.refreshUsage(["personal"])
      const resetMs = (ctl as any).usageBackoffUntil.get("personal") - Date.now()
      expect(resetMs).toBeLessThanOrEqual(usageBackoffMs(1))
      expect(resetMs).toBeGreaterThan(usageBackoffMs(1) - 5_000)
      // Ctrl+U still forces immediately, whatever the backoff.
      const sent = () => fake.sent.filter((r: any) =>
        r.method === "account_usage" && r.params.account_id === "personal")
      await ctl.retryUsage("personal")
      expect(sent().at(-1).params.force_rediscover).toBe(true)
    } finally {
      console.error = origError
      ctl.dispose()
    }
  })

  test("retryUsage during a pending refresh queues one force retry behind it", async () => {
    const fake = createFakeTransport({ methodDelayMs: { account_usage: 250 } })
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    const sent = () => fake.sent.filter((r: any) =>
      r.method === "account_usage" && r.params.account_id === "personal")
    await until(() => sent().length >= 1)
    const before = sent().length
    // Two Ctrl+U presses during the pending regular refresh queue
    // exactly one force_rediscover retry, not two and not zero.
    await Promise.all([ctl.retryUsage("personal"), ctl.retryUsage("personal")])
    expect(sent().length).toBe(before + 1)
    expect(sent().at(-1).params.force_rediscover).toBe(true)
    expect(store.get().toasts.some((t) => t.text.includes("already running"))).toBe(true)
    await until(() => store.get().accounts.find((a) => a.id === "personal")!.usage?.percent_used === 28)
    ctl.dispose()
  })

  test("a later usage schedule never replaces an earlier pending retry", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    ctl.usageMinIntervalMs = 0
    await ctl.boot()
    const count = () => fake.sent.filter((r: any) =>
      r.method === "account_usage" && r.params.account_id === "personal").length
    await until(() => store.get().accounts.find((a) => a.id === "personal")!.usage?.percent_used === 28)
    const before = count()
    ctl.scheduleUsageRefresh("personal", 30)
    ctl.scheduleUsageRefresh("personal", 60_000) // must not lose the 30 ms retry
    await until(() => count() > before, 1000)
    // And an earlier schedule still replaces a later one.
    const before2 = count()
    ctl.scheduleUsageRefresh("personal", 60_000)
    ctl.scheduleUsageRefresh("personal", 30)
    await until(() => count() > before2, 1000)
  })

  test("a finished reply schedules a throttled quota refresh", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    ctl.usageMinIntervalMs = 0
    await ctl.boot()
    const count = () => fake.sent.filter((r: any) =>
      r.method === "account_usage" && r.params.account_id === "personal").length
    await until(() => count() >= 1)
    const before = count()
    fake.emitEvent("message", { account_id: "personal", session_id: null, message: {
      seq: 900, id: "fin", role: "assistant", text: "done", at_ms: Date.now(),
      final: true, push: false, files: [] } })
    await until(() => count() > before, 4000)
    ctl.dispose()
  })

  test("usage failure does not break the UI or toast", async () => {
    const fake = createFakeTransport({ usageFails: true })
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await until(() => store.get().accounts.every((a) => a.usage_error === "usage service unavailable"))
    expect(store.get().phase).toBe("ready")
    expect(store.get().accounts.map((a) => a.id)).toEqual(["personal", "work", "research"])
    expect(store.get().toasts.some((t) => t.text.includes("usage service"))).toBe(false)
    expect(usageDetail(store.get().accounts[0]!)).toContain("unavailable")
  })

  test("remove/rename account are discoverable: palette, slash, help", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()

    // Palette lists remove + rename for every account, wired to the same flows.
    const cmds = paletteCommands(ctl, store.get())
    const labels = cmds.map((c) => c.label)
    expect(labels).toContain("Remove account: Work")
    expect(labels).toContain("Rename account: Work")
    expect(labels).toContain("Remove account: Personal")
    cmds.find((c) => c.id === "remove-account-work")!.run()
    let overlay = store.get().overlay
    expect(overlay?.kind).toBe("confirm")
    if (overlay?.kind === "confirm") {
      expect(overlay.title).toBe("Remove Work?")
      expect(overlay.body).toContain('"Work"')
      expect(overlay.body).toContain("purge")
      expect(overlay.alt?.label).toBe("Remove + purge")
      expect(overlay.danger).toBe(true)
    }
    cmds.find((c) => c.id === "rename-account-work")!.run()
    overlay = store.get().overlay
    expect(overlay?.kind).toBe("prompt")
    if (overlay?.kind === "prompt") {
      expect(overlay.action).toBe("rename_account")
      expect(overlay.target).toBe("work")
    }

    // Slash commands resolve by label, id and number; bare = focused account.
    expect(ctl.runSlash("/remove-account Work")).toBe(true)
    overlay = store.get().overlay
    if (overlay?.kind === "confirm") expect(overlay.title).toBe("Remove Work?")
    expect(ctl.runSlash("/rename-account 2")).toBe(true)
    overlay = store.get().overlay
    if (overlay?.kind === "prompt") expect(overlay.target).toBe("work")
    expect(ctl.runSlash("/remove-account nope")).toBe(true)
    expect(store.get().toasts.some((t) => t.text.includes('No account "nope"'))).toBe(true)

    // Help spells out where account actions live (and that right-click is the terminal's).
    const help = HELP.flatMap(([, rows]) => rows.map(([k, d]) => `${k} ${d}`)).join("\n")
    expect(help).toContain("/accounts")
    expect(help).toContain("x remove")
    expect(help).toContain("r rename")
    expect(help).toContain("right-click")
    expect(help).toContain("terminal")
  })

  test("auto-approve is opt-in per account via slash and palette", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    expect(store.get().accounts[0]?.auto_approve ?? "off").toBe("off")

    expect(ctl.runSlash("/auto-approve safe")).toBe(true)
    await until(() => store.get().accounts.find((a) => a.id === "personal")?.auto_approve === "safe")
    expect(store.get().accounts.find((a) => a.id === "personal")?.auto_approve).toBe("safe")
    expect(store.get().accounts.find((a) => a.id === "work")?.auto_approve).toBe("all") // demo seed
    expect(store.get().toasts.some((t) => t.text.includes("Auto-approve safe"))).toBe(true)

    const cmds = paletteCommands(ctl, store.get())
    expect(cmds.map((c) => c.label)).toContain("Auto-approve: Personal — safe (cycle off→safe→all)")
    expect(cmds.map((c) => c.label)).toContain("Turn auto-approve off: Personal")
    cmds.find((c) => c.id === "auto-approve-off-personal")!.run()
    await until(() => store.get().accounts.find((a) => a.id === "personal")?.auto_approve === "off")
    expect(store.get().accounts.find((a) => a.id === "personal")?.auto_approve).toBe("off")

    const help = HELP.flatMap(([, rows]) => rows.map(([k, d]) => `${k} ${d}`)).join("\n")
    expect(help).toContain("/auto-approve")
    expect(help).toContain("always ask")
  })

  test("auto-approve resolves every argument order, spaced and policy-word labels", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await ctl.renameAccount("work", "All Trading")
    await ctl.switchAccount("personal")
    const policyOf = (id: string) => store.get().accounts.find((a) => a.id === id)?.auto_approve ?? "off"
    const run = async (cmd: string, id: string, policy: "off" | "safe" | "all") => {
      expect(ctl.runSlash(cmd)).toBe(true)
      await until(() => policyOf(id) === policy)
      expect(policyOf(id)).toBe(policy)
    }
    // Focused account, bare and policy-only forms.
    await run("/auto-approve all", "personal", "all")
    await run("/auto-approve off", "personal", "off")
    // Policy first / last, label with spaces, label containing a policy word.
    await run("/auto-approve all All Trading", "work", "all")
    await run("/auto-approve All Trading off", "work", "off")
    await run("/auto-approve safe all trading", "work", "safe")
    // By number and by id, both orders.
    await run("/auto-approve 2 all", "work", "all")
    await run("/auto-approve off 2", "work", "off")
    await run("/auto-approve work safe", "work", "safe")
    // The slash-menu hint typed literally is not an account name.
    ctl.runSlash("/auto-approve [off|safe|all]")
    await until(() => store.get().toasts.some((t) => t.text.startsWith("Auto-approve for ")))
    expect(store.get().toasts.some((t) => t.text.includes("No account"))).toBe(false)
    // Unknown account names the accounts instead of the generic toast.
    ctl.runSlash("/auto-approve all nope")
    await until(() => store.get().toasts.some((t) => t.text.includes('No account "nope"')))
    expect(store.get().toasts.some((t) => t.text.includes("No account to set auto-approve on"))).toBe(false)
  })

  test("auto-approve before accounts load refreshes instead of toasting", async () => {
    const fake = createFakeTransport({ methodDelayMs: { accounts: 30 } })
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    // No boot: the account list is still empty, as right after launch.
    expect(store.get().accounts).toEqual([])
    expect(ctl.runSlash("/auto-approve all")).toBe(true)
    await until(() => store.get().accounts.find((a) => a.id === "personal")?.auto_approve === "all")
    expect(store.get().toasts.some((t) => t.text.includes("No account"))).toBe(false)
  })

  test("accounts overview: check, rename, sign-in again, remove with notices", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()

    // /accounts opens the overview overlay.
    expect(ctl.runSlash("/accounts")).toBe(true)
    expect(store.get().overlay?.kind).toBe("accounts")

    // Check now: account_check + usage refresh, structured ok notice.
    const checked = await ctl.checkAccount("work")
    expect(checked.level).toBe("ok")
    expect(checked.text).toContain("Work: signed in")
    expect(fake.sent.some((r: any) => r.method === "account_check" && r.params.account_id === "work")).toBe(true)
    expect(fake.sent.some((r: any) => r.method === "account_usage" && r.params.account_id === "work")).toBe(true)

    // Connect notice: sign in in any Chrome profile, then rescan. No
    // manual-login buttons any more.
    ctl.askConnect("work")
    const prompt = store.get().overlay
    expect(prompt?.kind).toBe("connect")
    if (prompt?.kind === "connect") {
      expect(prompt.accountId).toBe("work")
      expect(prompt.body).toContain("any Chrome profile")
      expect(prompt.body).toContain("rescan")
      expect(prompt.body).not.toContain("default browser")
    }
    ctl.openAccountsOverview()

    // Rename goes through the bridge and reopens the overview with a notice.
    const renamed = await ctl.renameAccount("work", "Trading")
    expect(renamed.level).toBe("ok")
    expect(fake.sent.find((r: any) => r.method === "account_rename")?.params)
      .toEqual({ account_id: "work", label: "Trading" })
    expect(store.get().accounts.find((a) => a.id === "work")!.label).toBe("Trading")
    const afterRename = store.get().overlay
    expect(afterRename?.kind).toBe("accounts")
    if (afterRename?.kind === "accounts") expect(afterRename.notice?.text).toContain("Trading")

    // Removing the focused account switches focus to the bridge's active id.
    await ctl.switchAccount("work")
    const removed = await ctl.removeAccount("work", true)
    expect(removed.level).toBe("ok")
    expect(removed.text).toContain("purged")
    expect(fake.sent.find((r: any) => r.method === "account_remove")?.params)
      .toEqual({ account_id: "work", purge: true })
    expect(store.get().accounts.map((a) => a.id)).toEqual(["personal", "research"])
    expect(store.get().activeAccountId).toBe("personal")
    expect(store.get().overlay?.kind).toBe("accounts")

    // Removing the last account is refused with a structured error notice.
    await ctl.removeAccount("personal")
    const refused = await ctl.removeAccount("research")
    expect(refused.level).toBe("error")
    expect(refused.text).toContain("last account")
    expect(store.get().accounts.map((a) => a.id)).toEqual(["research"])
    const afterRefusal = store.get().overlay
    if (afterRefusal?.kind === "accounts") expect(afterRefusal.notice?.level).toBe("error")
  })

  test("account card helpers: pill, meter, cookie expiry levels", () => {
    const base = { id: "x", label: "X", status: "signed_in" as const, connection: "online" as const, has_cookies: true }
    expect(accountPill(base)).toEqual({ label: "online", level: "ok" })
    expect(accountPill({ ...base, has_cookies: false })).toEqual({ label: "not connected", level: "crit" })
    expect(accountPill({ ...base, connection: "auth_needed" as const }).label).toBe("signed out")
    expect(meterBar(50, 10)).toBe("█████░░░░░")
    expect(meterBar(null, 4)).toBe("████")
    expect(meterBar(undefined, 4)).toBe("░░░░")
    const now = Date.now()
    expect(cookieExpiry({ ...base, cookie_expires_at: Math.floor(now / 1000) + 3 * 86400 }, now).level).toBe("warn")
    expect(cookieExpiry({ ...base, cookie_expires_at: Math.floor(now / 1000) - 60 }, now).level).toBe("crit")
    expect(cookieExpiry({ ...base, cookie_expires_at: Math.floor(now / 1000) + 90 * 86400 }, now).level).toBe("ok")
    expect(cookieExpiry({ ...base, has_cookies: false }, now).text).toContain("no login saved")
    expect(whenAgo(null, now)).toBe("never")
    expect(whenAgo(new Date(now - 2 * 3600_000).toISOString(), now)).toBe("2h ago")
  })

  test("account status labels, compact form and fleet summary", () => {
    const now = 1_700_000_000_000
    const base = { id: "x", label: "X", status: "signed_in" as const, connection: "online" as const, has_cookies: true }
    const at = (patch: object) => ({ ...base, ...patch }) as any
    expect(accountStatusLabel(at({ activity: "working", working: true, working_since: now - 2 * 60_000 }), now)).toBe("working 2m")
    expect(accountStatusLabel(at({ activity: "tool", working: true, working_since: now - 45_000 }), now)).toBe("running tool 45s")
    expect(accountStatusLabel(at({ activity: "browser", working: true, working_since: now - 60_000 }), now)).toBe("browser task 1m")
    expect(accountStatusLabel(at({ activity: "approval", pending_approvals: 1 }), now)).toBe("⚠ approval")
    expect(accountStatusLabel(at({ activity: "idle" }), now)).toBe("idle")
    expect(accountStatusLabel(at({ connection: "offline" }), now)).toBe("offline")
    expect(accountStatusLabel(at({ connection: "auth_needed", status: "signed_out" }), now)).toBe("sign-in needed")
    expect(accountStatusLabel(at({ connection: "connecting", status: "unknown" }), now)).toBe("connecting")
    // Thinking alone (older bridge) still reads as working; a richer
    // bridge label is kept, a stale one is not.
    expect(accountStatusLabel(at({ thinking: true, working_since: now - 90_000 }), now)).toBe("working 1m")
    expect(accountStatusLabel(at({ activity: "tool", activity_label: "running tool: search",
      working: true, working_since: now - 45_000 }), now)).toBe("running tool: search 45s")
    expect(accountStatusLabel(at({ activity: "idle", activity_label: "working" }), now)).toBe("idle")
    // Bridge priority: connection, then approval, then working.
    expect(accountActivity(at({ working: true, pending_approvals: 2 }))).toBe("approval")
    expect(accountActivity(at({ working: true, activity: "working", connection: "offline" }))).toBe("offline")
    expect(accountActivity(at({ pending_approvals: 1, connection: "offline" }))).toBe("offline")
    expect(accountStatusLabel(at({ activity: "approval", activity_label: "waiting approval",
      pending_approvals: 1 }), now)).toBe("⚠ approval")
    // Compact sidebar icon: working/tool/browser all spin with the
    // elapsed time attached; the frame advances with the tick and
    // cycles through every braille frame.
    expect(accountStatusCompact(at({ activity: "working", working_since: now - 2 * 60_000 }), now)).toBe("⠋2m")
    expect(accountStatusCompact(at({ activity: "tool", working_since: now - 45_000 }), now, 1)).toBe("⠙45s")
    expect(accountStatusCompact(at({ activity: "browser", working_since: now - 60_000 }), now, 2)).toBe("⠹1m")
    expect(accountStatusCompact(at({ activity: "working" }), now, 3)).toBe("⠸")
    const frames = SPINNER_FRAMES.map((_, tick) =>
      accountStatusCompact(at({ activity: "working", working_since: now - 60_000 }), now, tick))
    expect(frames).toEqual(SPINNER_FRAMES.map((f) => `${f}1m`))
    expect(spinnerFrame(SPINNER_FRAMES.length)).toBe(SPINNER_FRAMES[0])
    expect(accountStatusCompact(at({ pending_approvals: 1 }), now)).toBe("⚠")
    expect(accountStatusCompact(at({ activity: "idle" }), now)).toBe("●")
    expect(accountStatusCompact(at({ connection: "offline" }), now)).toBe("✕")
    expect(accountStatusCompact(at({ connection: "auth_needed", status: "signed_out" }), now)).toBe("!")
    expect(accountStatusCompact(at({ connection: "connecting", status: "unknown" }), now)).toBe("◌")
    expect(workingDuration(now - 65 * 60_000, now)).toBe("1h05m")
    expect(workingDuration(now - (3 * 60 + 5) * 60_000, now)).toBe("3h05m")
    expect(workingDuration(null, now)).toBe("")

    const fleet = [
      at({ activity: "working", working: true }), at({ activity: "tool", working: true }),
      at({ activity: "browser", working: true }), at({ pending_approvals: 1 }),
      at({ activity: "idle" }), at({ activity: "idle" }), at({ activity: "idle" }), at({ activity: "idle" }),
    ]
    expect(accountsStatusSummary(fleet)).toBe("3 working · 1 approval · 4 idle")
    expect(accountsStatusSummary(fleet, { short: true })).toBe("3 working · 1 approval")
    expect(accountsStatusSummary([at({ activity: "idle" }), at({ activity: "idle" })])).toBe("2 idle")
    expect(accountsStatusSummary([at({ activity: "idle" })], { short: true })).toBe("")
    expect(accountsStatusSummary([])).toBe("")
    expect(accountsStatusSummary([at({ connection: "offline" }), at({ activity: "idle" })]))
      .toBe("1 offline · 1 idle")
    // The sidebar/header form is icon + count, same order; the
    // overview keeps the words above.
    expect(accountsStatusSummaryCompact(fleet)).toBe("⠋3 · ⚠1 · ●4")
    expect(accountsStatusSummaryCompact(fleet, { tick: 1 })).toBe("⠙3 · ⚠1 · ●4")
    expect(accountsStatusSummaryCompact(fleet, { short: true })).toBe("⠋3 · ⚠1")
    expect(accountsStatusSummaryCompact([at({ activity: "idle" }), at({ activity: "idle" })])).toBe("●2")
    expect(accountsStatusSummaryCompact([at({ activity: "idle" })], { short: true })).toBe("")
    expect(accountsStatusSummaryCompact([])).toBe("")
    expect(accountsStatusSummaryCompact([
      at({ connection: "offline" }), at({ connection: "auth_needed", status: "signed_out" }),
      at({ connection: "connecting", status: "unknown" }), at({ activity: "idle" }),
    ])).toBe("✕1 · !1 · ◌1 · ●1")
    // Help explains every icon the sidebar can show.
    const help = HELP.flatMap(([, rows]) => rows.map(([k, d]) => `${k} ${d}`)).join("\n")
    for (const word of ["working", "approval", "idle", "offline", "sign-in", "connecting", "fleet summary"]) {
      expect(help).toContain(word)
    }
  })

  test("account_status and activity events patch rows without resetting working_since", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await until(() => store.get().accounts.some((a) => a.id === "research"))
    const row = (id: string) => store.get().accounts.find((a) => a.id === id)!
    // Fake fleet: Personal idle, Work approval, Research working ~2m.
    expect(accountActivity(row("personal"))).toBe("idle")
    expect(accountActivity(row("work"))).toBe("approval")
    expect(accountStatusLabel(row("research"))).toBe("working 2m")
    const researchSince = row("research").working_since!

    // Repeated drafts/thinking keep the original start.
    fake.emitEvent("draft", { account_id: "research", session_id: null, message: {
      seq: 500, id: "draft-500", role: "assistant", text: "…", at_ms: Date.now(),
      final: false, push: false, files: [] } })
    fake.emitEvent("thinking", { account_id: "research", session_id: null, since_ms: Date.now() })
    await Bun.sleep(20)
    expect(row("research").working_since).toBe(researchSince)
    expect(row("research").working).toBe(true)

    // Authoritative snapshot: tool flavour + its own start time.
    const toolSince = Date.now() - 45_000
    fake.emitEvent("account_status", { account_id: "research", connection: "online",
      thinking: true, working: true, working_since: toolSince,
      last_activity_at: Date.now(), activity: "tool", activity_label: "running tool",
      approvals: 0, pending_approvals: 0, unread: 3 })
    await until(() => row("research").activity === "tool")
    expect(row("research").working_since).toBe(toolSince)
    expect(row("research").unread).toBe(3)
    expect(accountStatusLabel(row("research"))).toBe("running tool 45s")

    // A draft after that keeps the tool flavour and start.
    fake.emitEvent("draft", { account_id: "research", session_id: null, message: {
      seq: 501, id: "draft-501", role: "assistant", text: "more", at_ms: Date.now(),
      final: false, push: false, files: [] } })
    await Bun.sleep(20)
    expect(row("research").activity).toBe("tool")
    expect(row("research").working_since).toBe(toolSince)

    // Idle clears working and the clock.
    fake.emitEvent("idle", { account_id: "research", session_id: null, replied: true })
    await until(() => row("research").activity === "idle")
    expect(row("research").working).toBe(false)
    expect(row("research").thinking).toBe(false)
    expect(row("research").working_since).toBeNull()

    // Approvals flip the row and back, keeping the working clock.
    const personalSince = Date.now() - 30_000
    fake.emitEvent("thinking", { account_id: "personal", session_id: null, since_ms: personalSince })
    await until(() => row("personal").working === true)
    expect(row("personal").working_since).toBe(personalSince)
    fake.setApprovals([{ id: "ap-p", session_id: null, title: "Post?", action: "Post",
      summary: "", details: [], expires_at_ms: null, revision: 1,
      options: [{ kind: "allow_once", label: "Allow" }] }], "personal")
    await until(() => row("personal").activity === "approval")
    expect(row("personal").pending_approvals).toBe(1)
    expect(row("personal").working_since).toBe(personalSince)
    fake.setApprovals([], "personal")
    await until(() => row("personal").activity === "working")
    expect(row("personal").pending_approvals).toBe(0)
    expect(row("personal").working_since).toBe(personalSince)

    // A landed final reply idles the account; connection loss shows
    // offline even though the row last said working.
    fake.emitEvent("message", { account_id: "personal", session_id: null, message: {
      seq: 502, id: "assistant-502", role: "assistant", text: "done", at_ms: Date.now(),
      final: true, push: false, files: [] } })
    await until(() => row("personal").activity === "idle")
    expect(row("personal").working_since).toBeNull()
    fake.emitEvent("thinking", { account_id: "personal", session_id: null, since_ms: Date.now() })
    await until(() => row("personal").activity === "working")
    fake.emitEvent("connection", { account_id: "personal", state: "offline" })
    await until(() => row("personal").activity === "offline")
    fake.emitEvent("connection", { account_id: "personal", state: "online" })
    await until(() => row("personal").activity === "working")
    fake.emitEvent("account_status", { account_id: "personal", connection: "online",
      thinking: false, working: false, working_since: null,
      last_activity_at: Date.now(), activity: "idle", activity_label: "idle",
      approvals: 0, pending_approvals: 0, unread: row("personal").unread })
    await until(() => row("personal").activity === "idle")
    expect(row("personal").working).toBe(false)
  })

  test("stale status_seq snapshots never turn the spinner off", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await until(() => store.get().accounts.some((a) => a.id === "personal"))
    await Bun.sleep(50)   // let boot's account refreshes land first
    const row = () => store.get().accounts.find((a) => a.id === "personal")!
    const since = Date.now() - 5_000
    fake.emitEvent("account_status", { account_id: "personal", connection: "online",
      thinking: true, working: true, working_since: since, activity: "working",
      activity_label: "working", approvals: 0, pending_approvals: 0,
      unread: 0, status_seq: 5 })
    await until(() => row().working === true)
    // An older snapshot arriving late (poll response computed before the
    // live event) must not win, as event or as an accounts row.
    fake.emitEvent("account_status", { account_id: "personal", connection: "online",
      thinking: false, working: false, working_since: null, activity: "idle",
      activity_label: "idle", approvals: 0, pending_approvals: 0,
      unread: 0, status_seq: 4 })
    fake.emitEvent("accounts_updated", { accounts: store.get().accounts.map((a) =>
      a.id === "personal"
        ? { ...a, working: false, thinking: false, working_since: null,
            activity: "idle" as const, activity_label: "idle", status_seq: 4 }
        : a) })
    await Bun.sleep(30)
    expect(row().working).toBe(true)
    expect(row().activity).toBe("working")
    expect(row().working_since).toBe(since)
    expect(row().status_seq).toBe(5)
  })

  test("connection events keep sign-in status; rescan reconnects an expired account", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    const work = () => store.get().accounts.find((a) => a.id === "work")!
    expect(work().status).toBe("signed_in")

    // connecting/offline must not erase the known sign-in status.
    fake.emitEvent("connection", { account_id: "work", state: "offline", detail: "network down" })
    await until(() => work().connection === "offline")
    expect(work().status).toBe("signed_in")
    fake.emitEvent("connection", { account_id: "work", state: "connecting" })
    await until(() => work().connection === "connecting")
    expect(work().status).toBe("signed_in")
    fake.emitEvent("connection", { account_id: "work", state: "auth_needed" })
    await until(() => work().status === "signed_out")
    fake.emitEvent("connection", { account_id: "work", state: "online" })
    await until(() => work().status === "signed_in")

    // A rescan that refreshes the focused account's expired login must
    // reconnect, reopen the chat and refresh sessions.
    store.set({ messages: [], sessions: { status: "idle" }, connection: "auth_needed",
      accounts: store.get().accounts.map((a) => a.id === "personal" ? { ...a, has_cookies: false } : a) })
    const mark = fake.sent.length
    await ctl.syncChromeAccounts()
    const methods = fake.sent.slice(mark).map((r: any) => r.method)
    expect(methods).toContain("accounts_sync_chrome")
    expect(methods.indexOf("connect")).toBeGreaterThan(methods.indexOf("accounts_sync_chrome"))
    expect(methods).toContain("open")
    expect(methods).toContain("sessions")
    expect(fake.sent.slice(mark).find((r: any) => r.method === "connect").params.account_id).toBe("personal")
    expect(store.get().connection).toBe("online")
    expect(store.get().messages.map((m) => m.seq)).toEqual([10, 11, 12, 13])
    await until(() => store.get().sessions.status === "ready")
    expect(store.get().sessions.data!.length).toBe(3)
  })

  test("new account asks to Connect via Chrome rescan; expired keeps its title", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await until(() => store.get().accounts.some((a) => a.id === "research"))

    // Adding an account with no cookies yet: "Connect", not "expired",
    // and the notice only offers rescanning Chrome profiles.
    await ctl.addAccount("Trading")
    await until(() => store.get().overlay?.kind === "connect")
    const overlay = store.get().overlay as any
    expect(overlay.title).toBe("Connect Trading")
    expect(overlay.accountId).toBe("trading")
    expect(overlay.body).toContain("any Chrome profile")

    // Rescan imports/updates from Chrome; Trading connects and the
    // notice closes itself. No manual login method is ever sent.
    await ctl.syncChromeAccounts()
    expect(fake.sent.some((r: any) => r.method === "login")).toBe(false)
    expect(store.get().accounts.find((a) => a.id === "trading")!.has_cookies).toBe(true)
    expect(store.get().overlay).toBeNull()
    expect(store.get().toasts.some((t) => t.text.includes("updated 1"))).toBe(true)

    // An account that had cookies and lost its login still says "expired".
    ctl.askConnect("work")
    const expired = store.get().overlay as any
    expect(expired.kind).toBe("connect")
    expect(expired.title).toBe("Work: muse.ai login expired")
  })

  test("importing a new account hints at removing the connect placeholder", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await until(() => store.get().accounts.some((a) => a.id === "research"))
    await ctl.addAccount("ACC 3")
    await until(() => store.get().overlay?.kind === "connect")
    // Background import creates a different account; ACC 3 stays cookieless.
    fake.emitEvent("accounts_updated", {
      accounts: store.get().accounts,
      summary: { imported: [{ id: "acc-9", label: "ACC 9" }], updated: [], skipped: [] },
    })
    await until(() => store.get().toasts.some((t) =>
      t.text.includes("Imported 1 (ACC 9)") || t.text.includes("placeholder")))
    expect(store.get().toasts.some((t) =>
      t.text.includes('"ACC 3" still has no login') && t.text.includes("✕"))).toBe(true)
    expect(store.get().overlay?.kind).toBe("connect")
  })

  test("fresh account auth noise does not toast over the connect prompt", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await ctl.addAccount("Trading")
    await until(() => store.get().overlay?.kind === "connect")
    await ctl.switchAccount("personal")
    const toastsBefore = store.get().toasts.length
    fake.emitEvent("connection", { account_id: "trading", state: "auth_needed" })
    fake.emitEvent("log", { account_id: "trading", level: "error",
      text: "no cookies at /Users/x/.config/muse-cli/accounts/trading/cookies.txt. " +
        "Run `muse-cli accounts login trading` after logging in at https://muse.ai/" })
    // Every toast path is suppressed centrally, not just the log handler.
    ctl.toast("Trading: no cookies at ~/.config/muse-cli/accounts/trading/cookies.txt", "error")
    ctl.toast("Run `muse-cli accounts login trading`", "error")
    await Bun.sleep(30)
    expect(store.get().toasts.length).toBe(toastsBefore)
    // But a background account that had cookies expiring still toasts.
    fake.emitEvent("connection", { account_id: "work", state: "auth_needed" })
    await until(() => store.get().toasts.some((t) => t.text.includes("Work: sign-in expired")))
  })

  test("slow account_add shows the account at once and recovers from timeout", async () => {
    const fake = createFakeTransport({ methodDelayMs: { account_add: 120 } })
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await until(() => store.get().accounts.some((a) => a.id === "research"))
    ctl.accountTimeoutMs = 30
    const adding = ctl.addAccount("Trading")
    // Optimistic row + progress toast immediately, before the bridge answers.
    expect(store.get().accounts.some((a) => a.label === "Trading" && a.connection === "connecting")).toBe(true)
    expect(store.get().toasts.some((t) => t.text.includes("Adding account"))).toBe(true)
    await adding
    // No bogus timeout error toast; the created account is focused and
    // the connect prompt opens without waiting for a connect round-trip.
    expect(store.get().toasts.some((t) => t.level === "error")).toBe(false)
    expect(store.get().accounts.map((a) => a.id)).toContain("trading")
    expect(store.get().accounts.some((a) => a.id.startsWith("adding:"))).toBe(false)
    expect(store.get().activeAccountId).toBe("trading")
    await until(() => store.get().overlay?.kind === "connect")
    expect((store.get().overlay as any).title).toBe("Connect Trading")
  })

  test("remove works for a default account and recovers from timeout", async () => {
    const fake = createFakeTransport({ methodDelayMs: { account_remove: 120 } })
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    // A "default" account is removable while others remain.
    await ctl.addAccount("Default")
    await until(() => store.get().accounts.some((a) => a.id === "default"))
    ctl.setOverlay(null)
    ctl.accountTimeoutMs = 30
    const removedDefault = await ctl.removeAccount("default", true)
    expect(removedDefault.level).toBe("ok")
    expect(store.get().accounts.some((a) => a.id === "default")).toBe(false)
    // Removing the focused account while Work remains also succeeds
    // despite the response timing out.
    const removed = await ctl.removeAccount("personal", false)
    expect(removed.level).toBe("ok")
    expect(store.get().accounts.map((a) => a.id)).toEqual(["work", "research"])
    expect(store.get().activeAccountId).toBe("work")
    expect(store.get().overlay?.kind).toBe("accounts")
  })

  test("rescan gives immediate feedback and surfaces bridge failure", async () => {
    const fake = createFakeTransport({ syncFails: "could not read Chrome profiles: profile is locked" })
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    const scanning = ctl.syncChromeAccounts()
    expect(store.get().toasts.some((t) => t.text.includes("Scanning Chrome profiles"))).toBe(true)
    expect(store.get().syncBusy).toBe(true)
    await scanning
    expect(store.get().syncBusy).toBe(false)
    expect(store.get().toasts.some((t) =>
      t.level === "error" && t.text.includes("profile is locked"))).toBe(true)
  })

  test("chrome sync summary text; build identity lands in the store", async () => {
    expect(chromeSyncText({ imported: 2, updated: 1, skipped: 0 })).toBe("Imported 2, updated 1 accounts from Chrome")
    expect(chromeSyncText({ imported: 1, updated: 0, skipped: 2 })).toBe("Imported 1 account from Chrome")
    expect(chromeSyncText({ imported: 0, updated: 0, skipped: 3 })).toContain("No new")
    // Real bridge shape: arrays of entry objects, labels listed.
    expect(chromeSyncText({ imported: [{ id: "acc-2", label: "ACC 2" }],
      updated: [{ id: "www", label: "www" }, { id: "default", label: "default" },
        { id: "acc-3", label: "ACC 3" }], skipped: [] }))
      .toBe("Imported 1 (ACC 2), updated 3 (www, default, ACC 3) accounts from Chrome")
    expect(chromeSyncText({ imported: [], updated: [], skipped: [{ reason: "expired" }] }))
      .toContain("No new")
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    expect(store.get().version).toBe("0.0.0-test")
    expect(store.get().bridgePath).toBe("/fake/bridge.py")
    await until(() => store.get().accounts.some((a) => a.id === "research"))
    expect(ctl.runSlash("/rescan")).toBe(true)
    await until(() => fake.sent.filter((r: any) => r.method === "accounts_sync_chrome").length >= 2)
  })

  test("openUrl hands only web links to the system opener", () => {
    const ctl = new Controller(new Bridge(createFakeTransport()), new Store())
    const calls: string[][] = []
    const real = Bun.spawn
    ;(Bun as any).spawn = (cmd: string[]) => {
      calls.push(cmd)
      return {} as any
    }
    try {
      ctl.openUrl("https://example.com/x")
      ctl.openUrl("file:///etc/passwd")
      ctl.openUrl("javascript:alert(1)")
    } finally {
      ;(Bun as any).spawn = real
    }
    expect(calls.length).toBe(1)
    expect(calls[0]!.at(-1)).toBe("https://example.com/x")
  })

  test("send shows a pending bubble, streams a draft, then lands the reply once", async () => {
    const store = new Store()
    const ctl = new Controller(new Bridge(createFakeTransport({ streamMs: 5 })), store)
    await ctl.boot()
    const p = ctl.send("hello")
    expect(store.get().pending.map((x) => x.text)).toEqual(["hello"])
    expect(store.get().thinkingSince).not.toBeNull()
    await p
    let sawDraft = false
    await until(() => {
      if (store.get().draft) sawDraft = true
      return !store.get().awaiting
    })
    const s = store.get()
    expect(sawDraft).toBe(true)
    expect(s.pending).toEqual([])
    expect(s.draft).toBeNull()
    const tail = s.messages.slice(-2)
    expect(tail.map((m) => m.role)).toEqual(["user", "assistant"])
    expect(new Set(s.messages.map((m) => m.seq)).size).toBe(s.messages.length)
  })

  // A controller on a hand-driven pipe: send responses and message
  // events land in exactly the order each test chooses.
  function manualSend() {
    const p = pipe()
    const store = new Store()
    store.set({
      phase: "ready", activeAccountId: "personal",
      accounts: [{ id: "personal", label: "Personal" } as any],
      messages: [{ seq: 10, id: "a10", role: "assistant", text: "before", at_ms: Date.now() - 1000,
        final: true, push: false, files: [] }],
    })
    const ctl = new Controller(new Bridge(p.t), store)
    const answer = (result: unknown) => {
      const req = JSON.parse(p.sent.at(-1)!)
      p.push({ id: req.id, result })
    }
    const fail = (message = "nope") => {
      const req = JSON.parse(p.sent.at(-1)!)
      p.push({ id: req.id, error: { kind: "gateway", message } })
    }
    const event = (message: any, sessionId: string | null = null, accountId = "personal") =>
      p.push({ event: "message", data: { account_id: accountId, session_id: sessionId, message } })
    const msg = (seq: number, role: string, text: string, extra: any = {}) => ({
      seq, id: `${role}-${seq}`, role, text, at_ms: Date.now(), final: true, push: false, files: [], ...extra,
    })
    return { p, store, ctl, answer, fail, event, msg }
  }

  test("send resolve marks the bubble sent; reply before a reformatted echo keeps order, echo dedupes", async () => {
    const { store, ctl, answer, event, msg } = manualSend()
    const sending = ctl.send("**Hello**   world\n\nagain")
    expect(store.get().pending[0]).toMatchObject({ account_id: "personal", session_id: null, after_seq: 10 })
    expect(store.get().pending[0]!.sent).toBeUndefined()
    answer({ sent: true, baseline: 10 })
    await sending
    // No echo yet, but the bridge confirmed: no longer "Sending…".
    expect(store.get().pending[0]).toMatchObject({ sent: true, baseline: 10 })
    // Before any reply lands the bubble sits after existing messages.
    expect(buildRows(store.get().messages, store.get().pending)
      .filter((r) => r.kind !== "day")
      .map((r) => r.kind === "pending" ? r.p.text : r.kind === "msg" ? r.m.text : "day"))
      .toEqual(["before", "**Hello**   world\n\nagain"])
    event(msg(12, "assistant", "reply first"))
    const rows = buildRows(store.get().messages, store.get().pending)
    expect(rows.filter((r) => r.kind !== "day").map((r) => r.kind === "pending" ? r.p.text : r.kind === "msg" ? r.m.text : "day"))
      .toEqual(["before", "**Hello**   world\n\nagain", "reply first"])
    event(msg(11, "user", "Hello world again"))
    expect(store.get().pending).toEqual([])
    expect(store.get().messages.filter((m) => m.role === "user")).toHaveLength(1)
  })

  test("image-only echo before send resolves retires the bubble once", async () => {
    const { store, ctl, answer, event, msg } = manualSend()
    ctl.addAttachment(attachmentFromBytes(new Uint8Array([137, 80, 78, 71]), "image/png", "shot.png"))
    const sending = ctl.sendComposer("")
    expect(store.get().pending[0]!.attachments).toHaveLength(1)
    event(msg(11, "user", "", { files: [{ path: "sandbox://workspace/shot.png", kind: "image", mime: "image/png" }] }))
    expect(store.get().pending).toEqual([])
    answer({ sent: true, baseline: 10 })
    await sending
    expect(store.get().pending).toEqual([])
    expect(store.get().messages.filter((m) => m.role === "user")).toHaveLength(1)
  })

  test("several pending sends keep order and reconcile independently", async () => {
    const { store, ctl, answer, event, msg } = manualSend()
    const first = ctl.send("first")
    answer({ sent: true, baseline: 10 })
    await first
    const second = ctl.send("second")
    answer({ sent: true, baseline: 10 })
    await second
    event(msg(13, "assistant", "both replies"))
    const rows = buildRows(store.get().messages, store.get().pending)
    expect(rows.filter((r) => r.kind !== "day").map((r) => r.kind === "pending" ? r.p.text : r.kind === "msg" ? r.m.text : "day"))
      .toEqual(["before", "first", "second", "both replies"])
    event(msg(12, "user", "second"))
    expect(store.get().pending.map((x) => x.text)).toEqual(["first"])
    event(msg(11, "user", "first"))
    expect(store.get().pending).toEqual([])
  })

  test("a failed send stays retryable and the retry reconciles", async () => {
    const { store, ctl, answer, fail, event, msg } = manualSend()
    const sending = ctl.send("retry this")
    fail()
    await sending
    const failed = store.get().pending[0]!
    expect(failed).toMatchObject({ failed: true, account_id: "personal", session_id: null })
    ctl.retry(failed.key)
    expect(store.get().pending).toHaveLength(1)
    expect(store.get().pending[0]!.key).not.toBe(failed.key)
    expect(store.get().pending[0]!.failed).toBeUndefined()
    answer({ sent: true, baseline: 10 })
    await until(() => store.get().pending[0]?.sent === true)
    event(msg(11, "user", "retry this"))
    expect(store.get().pending).toEqual([])
  })

  test("pending does not cross chats or accounts, and survives switching back", async () => {
    const store = new Store()
    const ctl = new Controller(new Bridge(createFakeTransport({ failFirstSend: true })), store)
    await ctl.boot()
    await ctl.send("only in main")
    expect(store.get().pending[0]).toMatchObject({ failed: true, account_id: "personal", session_id: null })
    await ctl.openChat({ session_id: "s-lisbon", title: "Trip to Lisbon" })
    expect(store.get().pending).toHaveLength(1)
    expect(store.get().pending.filter((x) => (x.session_id ?? null) === store.get().chat.session_id)).toEqual([])
    await ctl.switchAccount("work")
    expect(store.get().pending).toHaveLength(1)
    expect(store.get().pending.filter((x) => x.account_id === store.get().activeAccountId)).toEqual([])
    await ctl.switchAccount("personal")
    await ctl.openChat({ session_id: null, title: "main chat" })
    expect(store.get().pending[0]).toMatchObject({ text: "only in main", failed: true })
  })

  test("the reply landing ends the replying state before the bridge goes idle", async () => {
    const p = pipe()
    const store = new Store()
    new Controller(new Bridge(p.t), store)
    p.push({ event: "thinking", data: { session_id: null, since_ms: 1 } })
    expect(store.get().awaiting).toBe(true)
    p.push({ event: "message", data: { session_id: null, message: { seq: 2, id: "b", role: "assistant", text: "x", at_ms: 1, final: true, push: true, files: [] } } })
    expect(store.get().awaiting).toBe(true)
    const card = { id: "bt", kind: "browser_task", title: "Book", subtitle: null, url: null, status: null }
    p.push({ event: "message", data: { session_id: null, message: { seq: 2.5, id: "w", role: "assistant", text: "", at_ms: 1, final: true, push: false, files: [], card, widget: true } } })
    expect(store.get().awaiting).toBe(true)
    expect(store.get().thinkingSince).not.toBeNull()
    p.push({ event: "message", data: { session_id: null, message: { seq: 3, id: "c", role: "assistant", text: "y", at_ms: 1, final: true, push: false, files: [] } } })
    expect(store.get().awaiting).toBe(false)
    expect(store.get().thinkingSince).toBeNull()
  })

  test("a new unread count refreshes the chat list badges", async () => {
    const store = new Store()
    const fake = createFakeTransport()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await until(() => store.get().sessions.status === "ready")
    const lists = () => fake.sent.filter((r) => r.method === "sessions").length
    const before = lists()
    fake.emitEvent("unread", { unread_count: 5 })
    await until(() => lists() > before)
    fake.emitEvent("unread", { unread_count: 5 })
    await Bun.sleep(30)
    expect(lists()).toBe(before + 1)
  })

  test("an archive can be undone right away", async () => {
    const store = new Store()
    const fake = createFakeTransport()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    expect(ctl.canUndo()).toBe(false)
    await ctl.sessionOp("archive", "s-bread")
    expect(ctl.canUndo()).toBe(true)
    await ctl.undoArchive()
    expect(ctl.canUndo()).toBe(false)
    const ops = fake.sent.filter((r) => r.method === "session_op").map((r) => r.params.op)
    expect(ops).toEqual(["archive", "unarchive"])
  })

  test("events for another chat are ignored", async () => {
    const p = pipe()
    const store = new Store()
    new Controller(new Bridge(p.t), store)
    p.push({ event: "message", data: { session_id: "other", message: { seq: 1, id: "a", role: "assistant", text: "x", at_ms: 1, final: true, push: false, files: [] } } })
    expect(store.get().messages).toEqual([])
  })

  test("a slow detail never overwrites a newer one with the same title", async () => {
    const store = new Store()
    const ctl = new Controller(new Bridge(pipe().t), store)
    let release = () => {}
    const slow = ctl.showDetail("Same", undefined, () => new Promise<string>((r) => (release = () => r("old"))))
    await ctl.showDetail("Same", undefined, async () => "new")
    release()
    await slow
    expect((store.get().overlay as any).body).toBe("new")
  })

  test("a failed reaction puts the old one back", async () => {
    const p = pipe()
    const store = new Store()
    const ctl = new Controller(new Bridge(p.t), store)
    store.set({ feed: { status: "ready", data: [{ id: "u1", title: "t", reaction: "love" }] } })
    const done = ctl.react("u1", "dislike")
    expect(store.get().feed.data![0]!.reaction).toBe("dislike")
    const req = JSON.parse(p.sent.at(-1)!)
    p.push({ id: req.id, error: { kind: "gateway", message: "nope" } })
    await done
    expect(store.get().feed.data![0]!.reaction).toBe("love")
  })

  test("opening a deleted chat falls back to the main chat", async () => {
    const store = new Store()
    const ctl = new Controller(new Bridge(createFakeTransport()), store)
    await ctl.boot()
    await ctl.openChat({ session_id: "gone", title: "Gone" })
    expect(store.get().chat.session_id).toBeNull()
    expect(store.get().toasts.some((t) => t.text.includes("deleted"))).toBe(true)
  })

  test("slash commands switch views and never reach the agent", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await ctl.send("/goals")
    expect(store.get().view).toBe("goals")
    await until(() => store.get().goals.status === "ready")
    expect(fake.sent.some((r) => r.method === "send")).toBe(false)
    await ctl.send("/new Weekend plans")
    await until(() => store.get().chat.title === "Weekend plans")
    expect(store.get().chat.session_id).toMatch(/^s-/)
  })

  test("an unknown slash line is sent as a normal message", async () => {
    const fake = createFakeTransport()
    const ctl = new Controller(new Bridge(fake), new Store())
    await ctl.boot()
    await ctl.send("/shrug at this")
    expect(fake.sent.find((r) => r.method === "send")?.params.text).toBe("/shrug at this")
  })

  test("toggleTask pauses or resumes pausable tasks and skips fixed ones", async () => {
    const p = pipe()
    const store = new Store()
    const ctl = new Controller(new Bridge(p.t), store)
    await ctl.toggleTask({ id: "once", title: "One-off", enabled: true, pausable: false })
    expect(p.sent.length).toBe(0)
    expect(store.get().toasts.some((t) => t.text.includes("can't be paused"))).toBe(true)

    const t1 = { id: "t1", title: "Briefing", enabled: true, pausable: true, next_run: "2026-12-04T08:00:00Z" }
    const t2 = { id: "t2", title: "Plants", enabled: true, pausable: true, next_run: "2026-12-04T09:00:00Z" }
    store.set({ tasks: { status: "ready", data: { tasks: [t1, t2], runs: [] } }, selected: { ...store.get().selected, tasks: 0 } })

    const pauseDone = ctl.toggleTask(t1)
    const pauseReq = JSON.parse(p.sent.at(-1)!)
    expect(pauseReq.method).toBe("task_pause")
    expect(pauseReq.params).toEqual({ id: "t1" })
    p.push({ id: pauseReq.id, result: { job_id: "t1", enabled: false, changed: true } })
    await until(() => p.sent.length >= 3)
    const tasksReq1 = JSON.parse(p.sent[1]!)
    const runsReq1 = JSON.parse(p.sent[2]!)
    const t1Paused = { ...t1, enabled: false }
    p.push({ id: tasksReq1.id, result: { tasks: [t1Paused, t2] } })
    p.push({ id: runsReq1.id, result: { runs: [] } })
    await pauseDone
    // Pausing moves t1 after enabled tasks; selection should follow t1 to index 1.
    expect(store.get().selected.tasks).toBe(1)

    // Pressing p again resumes the same selected task and follows it back to index 0.
    const selectedAfterPause = sortTasks(store.get().tasks.data!.tasks)[store.get().selected.tasks]!
    expect(selectedAfterPause.id).toBe("t1")
    const resumeDone = ctl.toggleTask(selectedAfterPause)
    const resumeReq = JSON.parse(p.sent.at(-1)!)
    expect(resumeReq.method).toBe("task_resume")
    expect(resumeReq.params).toEqual({ id: "t1" })
    p.push({ id: resumeReq.id, result: { job_id: "t1", enabled: true, changed: true } })
    await until(() => p.sent.length >= 6)
    const tasksReq2 = JSON.parse(p.sent[4]!)
    const runsReq2 = JSON.parse(p.sent[5]!)
    p.push({ id: tasksReq2.id, result: { tasks: [t1, t2] } })
    p.push({ id: runsReq2.id, result: { runs: [] } })
    await resumeDone
    expect(store.get().selected.tasks).toBe(0)

    // Moving from t1 to t2 while t1's pause is in flight keeps t2 selected after re-sort.
    const t3 = { id: "t3", title: "Digest", enabled: true, pausable: true, next_run: "2026-12-04T10:00:00Z" }
    store.set({ tasks: { status: "ready", data: { tasks: [t1, t2, t3], runs: [] } }, selected: { ...store.get().selected, tasks: 0 } })
    const inFlight = ctl.toggleTask(t1)
    const pauseReq2 = JSON.parse(p.sent.at(-1)!)
    store.set((s) => ({ selected: { ...s.selected, tasks: 1 } })) // user moves to t2 before response arrives
    p.push({ id: pauseReq2.id, result: { job_id: "t1", enabled: false, changed: true } })
    await until(() => p.sent.length >= 9)
    const tasksReq3 = JSON.parse(p.sent[7]!)
    const runsReq3 = JSON.parse(p.sent[8]!)
    p.push({ id: tasksReq3.id, result: { tasks: [t1Paused, t2, t3] } })
    p.push({ id: runsReq3.id, result: { runs: [] } })
    await inFlight
    // After re-sort [t2, t3, t1Paused], selection must remap to index 0 (t2), not stay at 1 (t3).
    expect(store.get().selected.tasks).toBe(0)
    expect(sortTasks(store.get().tasks.data!.tasks)[store.get().selected.tasks]!.id).toBe("t2")
  })
})

describe("helpers", () => {
  test("when() reads server dates as local and says them like a person", () => {
    const now = new Date(2026, 10, 8, 15, 0).getTime()
    expect(parseDate("2026-11-08 12:09")).toBe(new Date(2026, 10, 8, 12, 9).getTime())
    expect(parseDate("2026-11-08")).toBe(new Date(2026, 10, 8).getTime())
    expect(parseDate("soon")).toBeNull()
    expect(when("2026-11-08 12:09", now)).toBe(clock(new Date(2026, 10, 8, 12, 9).getTime()))
    expect(when("2026-11-09 09:00", now)).toBe(`Tomorrow, ${clock(new Date(2026, 10, 9, 9).getTime())}`)
    expect(when("2026-11-07 18:20", now, true)).toBe("Yesterday")
    expect(when("2026-10-02", now)).toBe(new Date(2026, 9, 2).toLocaleDateString([], { month: "short", day: "numeric" }))
    expect(when("every Monday", now)).toBe("every Monday")
    expect(plural(1, "message")).toBe("1 message")
    expect(plural(3, "message")).toBe("3 messages")
    expect(fileName("sandbox://workspace/100%25%20done.png")).toBe("100% done.png")
    expect(fileName("sandbox://workspace/100% done.png")).toBe("100% done.png")
  })

  test("task schedules read like a person wrote them", () => {
    const now = new Date(2026, 10, 8, 14, 0).getTime()
    expect(cadence("interval@6h")).toBe("Every 6 hours")
    expect(cadence("interval@1d")).toBe("Every day")
    expect(cadence("interval@15m")).toBe("Every 15 minutes")
    expect(cadence("daily@08:39:00")).toBe(`Daily at ${clock(new Date(2026, 0, 1, 8, 39).getTime())}`)
    expect(cadence("runonce@2026-11-09T09:00:00", now)).toBe(`Once, Tomorrow, ${clock(new Date(2026, 10, 9, 9, 0).getTime())}`)
    expect(cadence("weekly@sun")).toBe("weekly@sun")
    expect(zone("UTC")).toBe("")
    expect(zone(Intl.DateTimeFormat().resolvedOptions().timeZone)).toBe("")
    expect(zone("Antarctica/South_Pole")).toBe("South Pole time")
  })

  test("tasks sort by next run, paused last, and get a name", () => {
    const t = (id: string, enabled: boolean, next_run: string | null) => ({ id, title: id, enabled, next_run, schedule: "interval@1h" })
    const sorted = sortTasks([t("off", false, null), t("later", true, "2026-11-09 09:00"), t("soon", true, "2026-11-08 15:00")])
    expect(sorted.map((x) => x.id)).toEqual(["soon", "later", "off"])
    expect(taskName({ id: "heartbeat", title: "", mode: "heartbeat" })).toBe("Heartbeat check-in")
    expect(runOutcome({ run_id: "r", job_id: "x", status: "succeeded", summary: '{"results":[]}' })).toMatchObject({ label: "Completed", note: "" })
    expect(runOutcome({ run_id: "f", job_id: "x", status: "completed", error: "Couldn't read a | b" })).toMatchObject({ label: "Failed", note: "Couldn't read a | b" })
    expect(runOutcome({ run_id: "s", job_id: "x", status: "succeeded", summary: "Skipped: nothing to do" })).toMatchObject({ label: "Skipped", note: "nothing to do" })
  })

  test("task summaries shorten known diagnostics without reclassifying unrelated notes", () => {
    expect(runPreview("heartbeat because HEARTBEAT.md has no instructions; no heartbeat inference was started.")).toBe("No heartbeat instructions")
    expect(runPreview("duplicatescheduledoccurrence: 1, runinprogress: 0")).toBe("Duplicate scheduled run")
    expect(runPreview("duplicatescheduledoccurrence: 0, runinprogress: 1")).toBe("duplicatescheduledoccurrence: 0, runinprogress: 1")
  })

  test("goal and idea details read as prose, not field dumps", () => {
    const g = goalDetail({
      goal: { goal_id: "g1", slug: "run", title: "Run", status: "active", momentum_status: "on_track", summary: "Week 6", sort_order: 0 },
      updates: [{ update_id: "u1", title: "Ran a 10k", summary: "Felt good", effective_at: "2026-11-01T09:00:00Z" }],
      associations: [
        { association_type: "cron", details: { title: "Long run reminder" } },
        { association_type: "cron", details: { id: "tempo-run-check", title: "tempo-run-check__daily@2026-10-23T10:39:00.md" } },
      ],
    })
    expect(g).toContain("- Task: Tempo run check")
    expect(g).toContain("**Status** · active · on track")
    expect(g).toContain("Ran a 10k — Felt good")
    expect(g).toContain("- Task: Long run reminder")
    expect(g).not.toMatch(/slug|sort|goal_id|g1/)
    const i = ideaDetail({ card: { ideaCardId: "i1", title: "Picnic", summary: "Find a park", primaryLabel: "Fun", buildStatus: "not_started", content: { buildSummary: "Checks the weather" }, items: [{ content: { title: "Weather", summary: "Sunny?" } }] } })
    expect(i).toContain("_Fun_")
    expect(i).toContain("**What your Muse would do** · Checks the weather")
    expect(i).toContain("- **Weather** — Sunny?")
    expect(i).not.toMatch(/not_started|i1/)
    expect(goalDetail({ title: "flat" })).toContain("flat")
  })

  test("mergeMessages dedupes by seq and keeps order", () => {
    const m = (seq: number, text = "") => ({ seq, id: String(seq), role: "user" as const, text, at_ms: 0, final: true, push: false, files: [] })
    expect(mergeMessages([m(3), m(1)], [m(2), m(3, "new")]).map((x) => [x.seq, x.text])).toEqual([
      [1, ""],
      [2, ""],
      [3, "new"],
    ])
    const w = (seq: number, id: string) => ({ ...m(seq), role: "assistant" as const, widget: true, card: { id, kind: "browser_task", title: "Book", subtitle: null, url: null, status: null } })
    expect(mergeMessages([w(4, "a"), m(5), w(6, "b")], [w(7, "a")]).map((x) => x.seq)).toEqual([5, 6, 7])
    expect(mergeMessages([w(7, "a")], [w(4, "a"), m(1)]).map((x) => x.seq)).toEqual([1, 7])
  })

  test("Up recalls this chat's messages, then what you sent, newest last and once each", () => {
    expect(recallList(["hi", "", "plan my week", "hi"], ["plan my week", "thanks"])).toEqual(["hi", "plan my week", "thanks"])
    expect(recallList([], [])).toEqual([])
  })

  test("truncate respects display width", () => {
    expect(truncate("hello world", 8)).toBe("hello w…")
    expect(truncate("日本語のテキスト", 7)).toBe("日本語…")
    expect(truncate("short", 10)).toBe("short")
    expect(truncateTitle("Daily planning for Friday", 16)).toBe("Daily planning…")
    expect(truncateTitle("Daily planning for Friday", 16, true)).toBe("Daily… Friday")
    expect(truncateTitle("Daily planning for 日本", 16, true)).toBe("Daily… for 日本")
  })

  test("dictation partials clip by grapheme and terminal display width", () => {
    const partial = "开头👩‍💻好e\u0301"
    const clipped = truncate(partial, 6, true)
    expect(clipped).toBe("…👩‍💻好e\u0301")
    expect(Bun.stringWidth(clipped)).toBe(6)
    expect(truncate(partial, 5, true)).toBe("…好e\u0301")
    expect(truncate(partial, 1, true)).toBe("…")
  })

  test("fuzzyScore prefers substrings and rejects non-matches", () => {
    expect(fuzzyScore("lis", "Trip to Lisbon")).toBeGreaterThan(fuzzyScore("lis", "Hide the chat list") - 1000)
    expect(fuzzyScore("xyz", "Trip to Lisbon")).toBe(-1)
    expect(fuzzyScore("ttl", "Trip to Lisbon")).toBeGreaterThan(0)
  })

  test("ago and countUnread", () => {
    const now = 1_000_000_000
    expect(ago(now - 10_000, now)).toBe("now")
    expect(ago(now - 5 * 60_000, now)).toBe("5m")
    expect(ago(now - 3 * 3_600_000, now)).toBe("3h")
    expect(countUnread({ total: 4 })).toBe(4)
    expect(countUnread({ counts: { a: 1, b: 2 } })).toBe(3)
    expect(countUnread("x")).toBeNull()
  })
})

import { afterEach, describe, expect, test } from "bun:test"
import { testRender } from "@opentui/react/test-utils"
import { App } from "../src/app"
import {
  accountAutoApprove, approvalAutoApproveReason, autoApproveStatusText,
  globalAutoApprovePolicy,
} from "../src/auto-approve"
import { Bridge } from "../src/bridge"
import { AppContext } from "../src/context"
import { Controller } from "../src/controller"
import { orchRows } from "../src/components/Orchestrator"
import { paletteCommands } from "../src/components/Overlays"
import type { Account, Approval } from "../src/protocol"
import { statusSegments } from "../src/status-line"
import { accountUsageError, humanizeError } from "../src/format"
import { accountErrorReason } from "../src/mentions"
import { Store, initialState } from "../src/store"
import { createFakeTransport } from "./fake"

const until = async (pred: () => boolean, ms = 3000) => {
  const start = Date.now()
  while (!pred()) {
    if (Date.now() - start > ms) throw new Error("timed out")
    await Bun.sleep(5)
  }
}

const acct = (over: Partial<Account> = {}): Account => ({
  id: "personal", label: "Personal", status: "signed_in", auto_approve: "off", ...over,
})
const card = (over: Partial<Approval> = {}): Approval => ({
  id: "ap-1", session_id: null, title: "Review", action: "Post a comment",
  summary: "", details: [], expires_at_ms: null, revision: 1,
  options: [{ kind: "allow_once", label: "Allow" }, { kind: "deny", label: "Deny" }],
  ...over,
})

describe("auto-approve policy resolution", () => {
  test("explicit per-account wins; absent/inherit takes the global default", () => {
    expect(accountAutoApprove(acct({ auto_approve: "off" }), "all"))
      .toMatchObject({ policy: "off", badge: "aa:off" })
    expect(accountAutoApprove(acct({ auto_approve: "off" }), "all").label)
      .toContain("global: all")
    expect(accountAutoApprove(acct({ auto_approve: undefined }), "all"))
      .toMatchObject({ policy: "all", inherited: true })
    expect(accountAutoApprove(acct({ auto_approve: "inherit" as any }), "safe").policy).toBe("safe")
    expect(accountAutoApprove(acct({ auto_approve: undefined })).policy).toBe("off")
    expect(accountAutoApprove(acct({ auto_approve: "junk" as any }), "all").policy).toBe("all")
    // Current bridge shape: effective + set + source + default.
    const inherited = accountAutoApprove(acct({
      auto_approve: "all", auto_approve_set: null,
      auto_approve_source: "global_default", auto_approve_default: "all",
    } as any))
    expect(inherited).toMatchObject({ policy: "all", inherited: true })
    expect(inherited.label).toContain("global default")
    const explicitOff = accountAutoApprove(acct({
      auto_approve: "off", auto_approve_set: "off",
      auto_approve_source: "account", auto_approve_default: "all",
    } as any))
    expect(explicitOff.policy).toBe("off")
    expect(explicitOff.label).toContain("tắt riêng")
  })

  test("global default is read defensively from any payload shape", () => {
    expect(globalAutoApprovePolicy({ auto_approve_default: "all" })).toBe("all")
    expect(globalAutoApprovePolicy({ global_auto_approve: "safe" })).toBe("safe")
    expect(globalAutoApprovePolicy({ board: { auto_approve_global: "all" } })).toBe("all")
    expect(globalAutoApprovePolicy({ auto_approve: { default: "safe" } })).toBe("safe")
    expect(globalAutoApprovePolicy({ auto_approve: "all" })).toBeUndefined()
    expect(globalAutoApprovePolicy(null)).toBeUndefined()
  })

  test("status text lists every account, marks off, names both ways on", () => {
    const text = autoApproveStatusText(
      [acct(), acct({ id: "work", label: "Work", auto_approve: "all" })], "safe", "personal")
    expect(text).toContain("Global default (backend): aa:safe")
    expect(text).toContain("Personal (focused): aa:off")
    expect(text).toContain("Work: aa:all")
    expect(text).toContain("⚠ Đang tắt (aa:off): Personal")
    expect(text).toContain("/auto-approve all --all-accounts")
    expect(text).toContain("/auto-approve all <account>")
  })

  test("status line: aa:off is crit, aa:safe ok, global mismatch spelled out", () => {
    const seg = (a: Account, global?: any) =>
      statusSegments(a, [a], null, Date.now(), 0, global).find((x) => x.key === "auto-approve")!
    expect(seg(acct())).toMatchObject({ text: "aa:off", level: "crit" })
    expect(seg(acct({ auto_approve: "safe" }))).toMatchObject({ text: "aa:safe", level: "ok" })
    expect(seg(acct({ auto_approve: "all" }))).toMatchObject({ text: "aa:all", level: "warn" })
    expect(seg(acct(), "all").text).toBe("aa:off (global:all)")
  })
})

describe("why a card was not auto-approved", () => {
  test("backend reason wins, under any field name, with the policy", () => {
    expect(approvalAutoApproveReason(
      card({ auto_approve_reason: "never-list: gửi tin" }), acct({ auto_approve: "all" })))
      .toBe("never-list: gửi tin [aa:all]")
    expect(approvalAutoApproveReason(
      card({ auto_approve_blocked_reason: "blocked here" }), acct())).toContain("blocked here")
    expect(approvalAutoApproveReason(
      card({ auto_approve_blocked_code: "policy_safe" } as any),
      acct({ auto_approve: "safe" }))).toContain("read-only")
  })

  test("no backend field: inferred from policy/card, never blank", () => {
    expect(approvalAutoApproveReason(card(), acct()))
      .toContain("aa:off")
    expect(approvalAutoApproveReason(card(), acct())).toContain("/auto-approve all --all-accounts")
    expect(approvalAutoApproveReason(
      card({ auto_approve_risk: "never" }), acct({ auto_approve: "all" })))
      .toContain("never-list")
    expect(approvalAutoApproveReason(
      card({ auto_approve_risk: "standard" }), acct({ auto_approve: "safe" })))
      .toContain("aa:safe")
    expect(approvalAutoApproveReason(
      card({ options: [{ kind: "allow_always", label: "Always" }] }),
      acct({ auto_approve: "all" }))).toContain("allow-once")
    expect(approvalAutoApproveReason(card(), acct({ auto_approve: "all" })))
      .toContain("backend chưa tự duyệt")
  })
})

describe("controller auto-approve flows", () => {
  async function boot() {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await until(() => store.get().accounts.length >= 2)
    return { fake, store, ctl }
  }

  test("/auto-approve with no arg shows every account + how to enable", async () => {
    const { store, ctl } = await boot()
    expect(ctl.runSlash("/auto-approve")).toBe(true)
    await until(() => store.get().overlay?.kind === "detail")
    const overlay = store.get().overlay as any
    expect(overlay.title).toBe("Auto-approve")
    expect(overlay.body).toContain("Personal")
    expect(overlay.body).toContain("aa:off")
    expect(overlay.body).toContain("Work")
    expect(overlay.body).toContain("aa:all")
    expect(overlay.body).toContain("/auto-approve all --all-accounts")
    expect(store.get().toasts.some((t) => t.text.startsWith("Auto-approve for Personal: aa:off"))).toBe(true)
  })

  test("/auto-approve global all sets every account, one summary toast", async () => {
    const { fake, store, ctl } = await boot()
    expect(ctl.runSlash("/auto-approve global all")).toBe(true)
    await until(() => store.get().accounts.every((a) => a.auto_approve === "all"))
    const calls = fake.sent.filter((r: any) => r.method === "account_auto_approve")
    // Global default first, then every account not already at aa:all.
    expect(calls[0].params).toEqual({ global: true, all_accounts: true, scope: "global", policy: "all" })
    expect(store.get().autoApproveGlobal).toBe("all")
    // Personal was explicitly off (global default alone cannot move
    // it); Work was already all and Research inherited the default.
    expect(calls.slice(1).map((r: any) => r.params.account_id)).toEqual(["personal"])
    await until(() => store.get().toasts.some((t) => t.text.includes("for all")))
    expect(store.get().toasts.filter((t) => t.text.includes("for all"))).toHaveLength(1)
    // Palette offers the same global + status entries.
    const labels = paletteCommands(ctl, store.get()).map((c) => c.label)
    expect(labels.some((l) => l.includes("--all-accounts"))).toBe(true)
    expect(labels.some((l) => l.startsWith("Auto-approve status:"))).toBe(true)
  })

  test("auto_approved removes the card, toasts once per burst, log twin suppressed, no resurrect", async () => {
    const { fake, store, ctl } = await boot()
    fake.setApprovals([card({ id: "ap-auto" })], "personal")
    await until(() => store.get().approvals.some((a) => a.id === "ap-auto"))
    fake.emitEvent("auto_approved",
      { account_id: "personal", id: "ap-auto", action: "Post a comment", policy: "all" })
    await until(() => !store.get().approvals.some((a) => a.id === "ap-auto"))
    await until(() => store.get().toasts.some((t) => t.text.includes("Auto-approved: Post a comment")))
    // The bridge's log twin + a duplicate event must not toast again.
    fake.emitEvent("log", { account_id: "personal", level: "info", text: "Auto-approved Post a comment (Personal)" })
    fake.emitEvent("auto_approved",
      { account_id: "personal", id: "ap-auto", action: "Post a comment", policy: "all" })
    await Bun.sleep(60)
    expect(store.get().toasts.filter((t) => t.text.includes("Auto-approved"))).toHaveLength(1)
    // A stale pending list cannot resurrect the decided card.
    fake.emitEvent("approvals", { account_id: "personal", pending: [card({ id: "ap-auto" })] })
    await Bun.sleep(60)
    expect(store.get().approvals.some((a) => a.id === "ap-auto")).toBe(false)
    // Nor can a needs-you inbox item pointing at it.
    const s = initialState()
    s.decidedApprovals = store.get().decidedApprovals
    s.orchestrator = { status: "ready", data: {
      paused: false, goals: [], tasks: [],
      inbox: [{ id: "oi-x", kind: "approval", text: "dup", approval_id: "ap-auto",
        account_id: "personal", created_at: 1, resolved_at: null }],
    } }
    expect(orchRows(s).needs).toEqual([])
    void ctl
  })

  test("burst of auto-approvals coalesces into one counted toast", async () => {
    const { fake, store } = await boot()
    for (const id of ["b1", "b2", "b3"])
      fake.emitEvent("auto_approved", { account_id: "work", id, action: `Act ${id}`, policy: "all" })
    await until(() => store.get().toasts.some((t) => t.text.includes("Auto-approved 3 cards")))
    expect(store.get().toasts.filter((t) => t.text.includes("Auto-approved"))).toHaveLength(1)
  })

  test("F2 open refreshes first: a stale card the backend cleared never opens the picker", async () => {
    const { fake, store, ctl } = await boot()
    // Card only in local state (backend already auto-decided it).
    store.set({ approvals: [{ ...card({ id: "ap-stale" }), account_id: "personal", account_label: "Personal" }] })
    const opened = await ctl.openApprovals()
    expect(opened).toBe(false)
    expect(store.get().overlay?.kind).not.toBe("approvals")
    expect(store.get().approvals).toEqual([])
    expect(fake.sent.some((r: any) => r.method === "approvals" && r.params.account_id === "personal")).toBe(true)
    expect(store.get().toasts.some((t) => t.text.includes("Không còn approval"))).toBe(true)
  })

  test("F2 open refreshes every account with a card, then shows survivors with reasons", async () => {
    const { fake, store, ctl } = await boot()
    fake.setApprovals([card({ id: "ap-w" })], "work")
    fake.setApprovals([card({ id: "ap-p" })], "personal")
    await until(() => store.get().approvals.length === 2)
    // Let the auto-open refresh settle, then F2 from a closed picker.
    await until(() => !store.get().approvalsRefreshing)
    ctl.setOverlay(null)
    fake.sent.length = 0
    expect(await ctl.openApprovals()).toBe(true)
    expect(store.get().overlay?.kind).toBe("approvals")
    const refreshed = fake.sent.filter((r: any) => r.method === "approvals")
      .map((r: any) => r.params.account_id).sort()
    expect(refreshed).toEqual(["personal", "work"])
  })

  test("needs-you decide refreshes first and never decides an auto-cleared card", async () => {
    const { fake, store, ctl } = await boot()
    const stale = { ...card({ id: "ap-gone" }), account_id: "work", account_label: "Work" }
    store.set({ approvals: [stale] })
    await ctl.orchDecide(stale, true)
    expect(fake.sent.some((r: any) => r.method === "approvals" && r.params.account_id === "work")).toBe(true)
    expect(fake.sent.some((r: any) => r.method === "approval_decide")).toBe(false)
    expect(store.get().toasts.some((t) => t.text.includes("đã được tự duyệt"))).toBe(true)

    fake.setApprovals([card({ id: "ap-live" })], "work")
    await until(() => store.get().approvals.some((a) => a.id === "ap-live"))
    const live = store.get().approvals.find((a) => a.id === "ap-live")!
    await ctl.orchDecide(live, true)
    expect(fake.sent.filter((r: any) => r.method === "approval_decide")
      .map((r: any) => r.params)).toEqual(
      [{ account_id: "work", id: "ap-live", decision: "allow_once", revision: 1 }])
  })

  test("background approval toast carries the not-auto-approved reason", async () => {
    const { fake, store } = await boot()
    fake.setApprovals([card({ id: "ap-bg", auto_approve_blocked_reason: "gửi tin ra ngoài" })], "work")
    await until(() => store.get().toasts.some((t) =>
      t.text.includes("needs approval") && t.text.includes("Không tự duyệt: gửi tin ra ngoài")))
  })

  test("global default from a payload is stored and shown", async () => {
    const { fake, store, ctl } = await boot()
    fake.emitEvent("accounts_updated", {
      accounts: store.get().accounts, auto_approve_default: "all",
    })
    await until(() => store.get().autoApproveGlobal === "all")
    ctl.showAutoApproveStatus()
    const overlay = store.get().overlay as any
    expect(overlay.body).toContain("Global default (backend): aa:all")
    // Personal is explicitly off, so it still reads off (the mismatch).
    expect(overlay.body).toContain("Personal")
    expect(overlay.body).toContain("aa:off")
  })
})

describe("rendered auto-approve surfaces", () => {
  let setup: Awaited<ReturnType<typeof testRender>> | null = null
  afterEach(() => { setup?.renderer.destroy(); setup = null })

  test("picker + banner show aa:off and the reason; auto-approved toast visible, picker closes", async () => {
    const store = new Store()
    const fake = createFakeTransport({ streamMs: 2 })
    const ctl = new Controller(new Bridge(fake), store)
    setup = await testRender(
      <AppContext.Provider value={{ ctl, store }}><App /></AppContext.Provider>,
      { width: 144, height: 40, exitOnCtrlC: false })
    ;(globalThis as any).IS_REACT_ACT_ENVIRONMENT = false
    await ctl.boot()
    const frame = async (pred: (f: string) => boolean, ms = 3000) => {
      const start = Date.now(); let last = ""
      while (Date.now() - start < ms) {
        await setup!.renderOnce(); last = setup!.captureCharFrame()
        if (pred(last)) return last
        await Bun.sleep(10)
      }
      throw new Error(`frame never matched:\n${last}`)
    }
    // Sidebar policy badges are always visible.
    const home = await frame((x) => x.includes("aa:off") && x.includes("aa:all"))
    expect(home).toContain("Personal")
    // A card with no backend reason still explains itself (aa:off).
    fake.setApprovals([card({ id: "ap-ui", action: "Post a comment" })], "personal")
    const picker = await frame((x) =>
      x.includes("Approvals") && x.includes("Không tự duyệt") && x.includes("aa:off"))
    expect(picker).toContain("/auto-approve")
    // Backend auto-decides it: toast shows, picker closes, no resurrect.
    fake.emitEvent("auto_approved",
      { account_id: "personal", id: "ap-ui", action: "Post a comment", policy: "all" })
    await frame((x) => x.includes("Auto-approved: Post a comment"))
    await until(() => store.get().overlay === null)
    fake.emitEvent("approvals", { account_id: "personal", pending: [card({ id: "ap-ui" })] })
    await Bun.sleep(80)
    expect(store.get().approvals.some((a) => a.id === "ap-ui")).toBe(false)
    expect(store.get().overlay).toBeNull()
  })
})

describe("--all-accounts + offline/usage humanizing (screenshot case)", () => {
  async function boot() {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    await ctl.boot()
    await until(() => store.get().accounts.length >= 2)
    return { fake, store, ctl }
  }

  test("/auto-approve all --all-accounts (+safe/off, flag-first) sets every account", async () => {
    const { fake, store, ctl } = await boot()
    expect(ctl.runSlash("/auto-approve all --all-accounts")).toBe(true)
    await until(() => store.get().accounts.every((a) => a.auto_approve === "all"))
    const calls = fake.sent.filter((r: any) => r.method === "account_auto_approve")
    expect(calls[0].params).toMatchObject({ global: true, all_accounts: true, policy: "all" })
    expect(ctl.parseAutoApprove("safe --all-accounts")).toMatchObject({ policy: "safe", global: true })
    expect(ctl.parseAutoApprove("--all-accounts off")).toMatchObject({ policy: "off", global: true })
    expect(ctl.parseAutoApprove("--all-accounts")).toMatchObject({ global: true, status: true })
    // Bare status names the off account and the fleet command.
    ctl.runSlash("/auto-approve")
    const overlay = store.get().overlay as any
    expect(overlay.body).toContain("/auto-approve all --all-accounts")
  })

  test("gateway 400 / usage errors humanize, raw payload never shown", () => {
    const raw = 'gateway 400: {"error":{"code":"bad_request","message":"' + "x".repeat(300) + '"}}'
    const conn = humanizeError(raw, "connection")
    expect(conn).toContain("Gateway từ chối yêu cầu (400)")
    expect(conn).toContain("Mở profile".toLowerCase())
    expect(conn).not.toContain("{")
    expect(conn.length).toBeLessThan(160)
    const a = acct({
      label: "RE game", connection: "offline",
      login_error: raw, usage_error: raw,
    } as any)
    expect(accountErrorReason(a)).toContain("(400)")
    expect(accountUsageError(a)).toContain("Không đọc được usage")
    expect(accountUsageError(a)).not.toContain("xxx")
    expect(humanizeError("fetch failed: ECONNRESET", "usage")).toContain("lỗi mạng")
    expect(humanizeError("", "usage")).toContain("Ctrl+U")
    expect(humanizeError(null, "connection", "unauthorized", 401)).toContain("(401)")
  })

  test("overview card: RE game offline — policy, reason, next step all visible, no raw payload", async () => {
    const fake = createFakeTransport()
    const store = new Store()
    const ctl = new Controller(new Bridge(fake), store)
    const raw = 'gateway 400: {"error":{"message":"' + "y".repeat(400) + '"}}'
    const setup = await testRender(
      <AppContext.Provider value={{ ctl, store }}><App /></AppContext.Provider>,
      { width: 120, height: 44 })
    await ctl.boot()
    await until(() => store.get().accounts.length >= 2)
    store.set({
      accounts: store.get().accounts.map((a) => a.id === "personal" ? {
        ...a, label: "RE game", alias: "rg", connection: "offline",
        auto_approve: "off", auto_approve_set: "off", auto_approve_source: "account",
        usage: null, usage_error: raw, login_error: raw,
        login_browser: "chrome", login_profile: "Profile 20",
        login_profile_name: "RE game",
        cookie_expires_at: "2027-01-13T00:00:00Z",
      } as any : a),
    })
    ctl.openAccountsOverview()
    try {
      let flat = ""
      for (let i = 0; i < 100; i++) {
        await setup.renderOnce()
        try { flat = setup.captureCharFrame().replace(/\s+/g, " ") } catch { await Bun.sleep(20); continue }
        if (flat.includes("RE game") && flat.includes("Mở profile")) break
        await Bun.sleep(10)
      }
      expect(flat).toContain("RE game")
      expect(flat).toContain("aa:off")
      expect(flat).not.toContain("auto-a…")
      expect(flat).toContain("/auto-approve all --all-accounts")
      expect(flat).toContain("Gateway từ chối yêu cầu (400)")
      expect(flat).toContain("Không đọc được usage")
      expect(flat).toContain("Chrome · RE game (Profile 20)")
      expect(flat).toContain("Mở profile")
      expect(flat).toContain("login expires Jan 13, 2027")
      expect(flat).not.toContain("yyyy")
    } finally { setup.renderer.destroy() }
  })
})

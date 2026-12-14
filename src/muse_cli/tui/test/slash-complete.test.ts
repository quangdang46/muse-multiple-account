import { describe, expect, test } from "bun:test"
import { slashSuggestions } from "../src/slash-complete"
import type { Account } from "../src/protocol"

const accounts: Account[] = [
  { id: "personal", label: "Personal", status: "signed_in", auto_approve: "safe" },
  { id: "work", label: "All Trading", status: "signed_in", auto_approve: "off" },
  { id: "research", label: "Research", status: "signed_out" },
]
const suggest = (text: string) => slashSuggestions(text, accounts, "personal")
const labels = (text: string) => suggest(text).map((s) => s.label)
const inserts = (text: string) => suggest(text).map((s) => s.insert)

describe("slash argument autocomplete", () => {
  test("command stage still suggests commands, no-arg ones submit on Enter", () => {
    expect(labels("/auto")).toContain("/auto-approve")
    const main = suggest("/main")
    expect(main[0]).toMatchObject({ label: "/main", insert: "/main", submit: true })
    const auto = suggest("/auto-approve")[0]!
    expect(auto.insert).toBe("/auto-approve ")
    expect(auto.submit).toBe(false)
  })

  test("/auto-approve suggests policies with descriptions and the current one", () => {
    const rows = suggest("/auto-approve ")
    // Policies for the focused account, then global, then every account
    // with its aa: badge (off marked) — no guessing who still asks.
    expect(rows.map((r) => r.label)).toEqual(
      ["off", "safe", "all", "--all-accounts", "global", "Personal", "All Trading", "Research"])
    expect(rows[1]!.desc).toContain("current")
    expect(rows[1]!.desc).toContain("aa:safe")
    expect(rows[2]!.insert).toBe("/auto-approve all")
    expect(rows[3]!.insert).toBe("/auto-approve all --all-accounts")
    expect(rows[3]!.desc).toContain("aa:off")
    expect(rows[4]!.insert).toBe("/auto-approve global ")
    expect(rows[4]!.desc).toContain("aa:off")
    expect(rows[5]!.desc).toContain("aa:safe")
    expect(rows[6]!.desc).toContain("aa:off ⚠")
    expect(rows[7]!.desc).toContain("aa:off ⚠")
    // Typing filters by prefix/fuzzy.
    expect(labels("/auto-approve a")).toContain("all")
    expect(labels("/auto-approve sa")).toEqual(["safe"])
    // A complete policy needs no menu: Enter runs it for the focused account.
    expect(suggest("/auto-approve all")).toEqual([])
  })

  test("after a policy, accounts are suggested with the focused one marked", () => {
    const rows = suggest("/auto-approve all ")
    expect(rows.map((r) => r.label)).toEqual(
      ["--all-accounts", "global", "Personal", "All Trading", "Research"])
    expect(rows[0]!.insert).toBe("/auto-approve all --all-accounts")
    expect(rows[0]!.desc).toContain("aa:off")
    expect(rows[1]!.insert).toBe("/auto-approve all global")
    expect(rows[2]!.desc).toContain("● focused")
    expect(rows[2]!.desc).toContain("personal")
    expect(rows[3]!.insert).toBe("/auto-approve all All Trading")
    expect(rows[3]!.desc).toContain("aa:off ⚠")
    // Flag variants complete both ways and then close.
    expect(inserts("/auto-approve safe --")).toContain("/auto-approve safe --all-accounts")
    expect(inserts("/auto-approve --all-accounts ")).toEqual([
      "/auto-approve off --all-accounts", "/auto-approve safe --all-accounts",
      "/auto-approve all --all-accounts"])
    expect(suggest("/auto-approve all --all-accounts")).toEqual([])
    expect(suggest("/auto-approve --all-accounts all ")).toEqual([])
    // Filtering by a spaced label, then exact = complete.
    expect(labels("/auto-approve all All Tr")).toEqual(["All Trading"])
    expect(suggest("/auto-approve all All Trading")).toEqual([])
    expect(suggest("/auto-approve all Personal ")).toEqual([])
  })

  test("account-first order completes the policy next", () => {
    expect(inserts("/auto-approve Personal ")).toEqual([
      "/auto-approve Personal off",
      "/auto-approve Personal safe",
      "/auto-approve Personal all",
    ])
    expect(labels("/auto-approve Personal a")).toEqual(["all"])
    expect(suggest("/auto-approve Personal all")).toEqual([])
    // A partial first token offers policies and account names.
    expect(labels("/auto-approve Per")).toContain("Personal")
    expect(inserts("/auto-approve Per")).toContain("/auto-approve Personal ")
  })

  test("account commands suggest label + id, focused first", () => {
    for (const cmd of ["/account", "/remove-account", "/rename-account"]) {
      const rows = suggest(`${cmd} `)
      expect(rows.map((r) => r.label)).toEqual(["Personal", "All Trading", "Research"])
      expect(rows[0]!.desc).toContain("● focused")
      expect(rows[1]!.insert).toBe(`${cmd} All Trading`)
      expect(labels(`${cmd} res`)).toEqual(["Research"])
      expect(labels(`${cmd} wor`)).toEqual(["All Trading"]) // by id prefix
      expect(suggest(`${cmd} Research`)).toEqual([])
    }
  })

  test("/auto-approve global completes policies; global default shows", () => {
    expect(inserts("/auto-approve global ")).toEqual([
      "/auto-approve global off",
      "/auto-approve global safe",
      "/auto-approve global all",
    ])
    expect(labels("/auto-approve gl")).toContain("global")
    expect(suggest("/auto-approve global all")).toEqual([])
    expect(suggest("/auto-approve all global")).toEqual([])
    const withGlobal = slashSuggestions("/auto-approve ", accounts, "personal", "all")
    expect(withGlobal[0]!.desc).toContain("global default aa:all")
    // Research has no explicit policy: it inherits the global default.
    expect(withGlobal.find((r) => r.label === "Research")!.desc).toContain("aa:all")
    // All Trading is explicitly off: shown as off despite the global.
    expect(withGlobal.find((r) => r.label === "All Trading")!.desc).toContain("aa:off ⚠")
  })

  test("/attach suggests paste instead of making the user type a path", () => {
    const rows = suggest("/attach ")
    expect(rows.map((r) => r.label)).toEqual(["Paste clipboard image", "Image file path"])
    expect(rows[0]).toMatchObject({ args: "Ctrl+V", insert: "/paste-image" })
    expect(labels("/attach ctrl")).toEqual(["Paste clipboard image"])
    // A path being typed or dropped closes the menu.
    expect(suggest("/attach ~/shot.png")).toEqual([])
    expect(suggest("/attach /tmp/shot.png")).toEqual([])
  })

  test("free-text and ordinary messages get no suggestions", () => {
    expect(suggest("/new ")).toEqual([])
    expect(suggest("/rename some title")).toEqual([])
    expect(suggest("hello /auto-approve ")).toEqual([])
    expect(suggest("/auto-approve all\nnext line")).toEqual([])
    expect(suggest("plain message")).toEqual([])
  })
})

import { TextAttributes } from "@opentui/core"
import { useKeyboard } from "@opentui/react"
import { useEffect } from "react"
import { useApp, useDims, useS, useTick } from "../context"
import { truncate } from "../format"
import { loginProfileView } from "../mentions"
import { theme } from "../theme"

// /login overlay: pick a browser profile. Signed-in profiles import at
// once; the rest open for muse.ai sign-in and the picker waits, with
// Rescan (auto-imports once the login lands) and Cancel. Esc closes;
// the sidebar ⟳ Import auto-scan stays available either way.

const SPIN = ["◐", "◓", "◑", "◒"] as const

export function LoginPicker() {
  const { ctl, store } = useApp()
  const picker = useS((s) => s.loginPicker)
  const dims = useDims()
  const waiting = picker?.status === "waiting"
  const tick = useTick(200, waiting || picker?.status === "loading" || picker?.status === "importing")
  const profiles = (picker?.profiles ?? []).map(loginProfileView)
  const index = Math.min(picker?.index ?? 0, Math.max(0, profiles.length - 1))
  const width = Math.max(40, Math.min(84, dims.width - 4))
  const inner = width - 6

  // While waiting for a sign-in, re-list quietly; the login landing in
  // the profile imports it without another keypress.
  useEffect(() => {
    if (!waiting) return
    const id = setInterval(() => { void ctl.rescanLoginProfiles() }, 4000)
    return () => clearInterval(id)
  }, [waiting, ctl])

  useKeyboard((key) => {
    // Read the store, not the render closure: fast ↑↓ presses can
    // outrun a rerender and would all step from the same index.
    const picker = store.get().loginPicker
    if (!picker) return
    const profiles = (picker.profiles ?? []).map(loginProfileView)
    const index = Math.min(picker.index ?? 0, Math.max(0, profiles.length - 1))
    const waiting = picker.status === "waiting"
    if (key.name === "escape") {
      key.preventDefault()
      if (waiting) ctl.cancelLoginWait()
      else ctl.closeLoginPicker()
      return
    }
    if (waiting) {
      if (key.name === "r" || key.name === "return") {
        key.preventDefault()
        void ctl.rescanLoginProfiles()
      } else if (key.name === "c") {
        key.preventDefault()
        ctl.cancelLoginWait()
      }
      return
    }
    if (key.name === "up" || key.name === "k") {
      key.preventDefault()
      store.set({ loginPicker: { ...picker, index: Math.max(0, index - 1) } })
    } else if (key.name === "down" || key.name === "j") {
      key.preventDefault()
      store.set({ loginPicker: { ...picker, index: Math.min(profiles.length - 1, index + 1) } })
    } else if (key.name === "return" || key.name === "space") {
      key.preventDefault()
      const profile = profiles[index]
      if (profile) void ctl.pickLoginProfile(profile.raw)
    } else if (key.name === "r") {
      key.preventDefault()
      void ctl.loadLoginProfiles()
    }
  })

  if (!picker) return null
  const waitingProfile = profiles.find((p) => p.key === picker.waitingKey)
  const btn = (label: string, color: string, onClick: () => void) => (
    <box flexShrink={0} backgroundColor={theme.raised} paddingX={1}
      onMouseDown={(e) => { e.stopPropagation(); onClick() }}>
      <text fg={color} attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">{label}</text>
    </box>
  )

  return (
    <box position="absolute" left={0} top={0} width="100%" height="100%" alignItems="center" zIndex={50}>
      <box height={Math.max(1, Math.floor(dims.height * 0.12))} />
      <box width={width} border borderStyle="rounded" borderColor={theme.metaBlue}
        backgroundColor={theme.card} flexDirection="column" paddingX={2} paddingBottom={1}>
        <box height={2} paddingTop={1} flexShrink={0} flexDirection="row" gap={1}>
          <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="none" selectable={false}>
            Login — chọn browser profile
          </text>
          <box flexGrow={1} />
          <text fg={theme.textFaint} wrapMode="none" selectable={false}>Esc đóng</text>
        </box>
        <text fg={theme.textMuted} wrapMode="word" selectable={false}>
          Profile đã đăng nhập muse.ai sẽ import ngay. Profile chưa đăng nhập sẽ mở trình duyệt để bạn đăng nhập, rồi Rescan.
        </text>
        {picker.status === "loading" ? (
          <text fg={theme.link} marginTop={1} selectable={false}>
            {`${SPIN[tick % 4]} Đang quét browser profiles…`}
          </text>
        ) : null}
        {picker.error ? (
          <box marginTop={1} border borderStyle="rounded" borderColor={theme.red}
            backgroundColor={theme.surface} paddingX={1} flexDirection="column">
            <text fg={theme.text} wrapMode="word">{`⚠ ${picker.error}`}</text>
            <box flexDirection="row" gap={1} marginTop={0}>
              {btn("[R] Rescan profiles", theme.link, () => void ctl.loadLoginProfiles())}
              {btn("⟳ Import (auto-scan)", theme.green, () => { ctl.closeLoginPicker(); void ctl.syncChromeAccounts() })}
            </box>
          </box>
        ) : null}
        {waiting ? (
          <box marginTop={1} border borderStyle="rounded" borderColor={theme.yellow}
            backgroundColor={theme.surface} paddingX={1} flexDirection="column">
            <text fg={theme.yellow} attributes={TextAttributes.BOLD} wrapMode="word" selectable={false}>
              {`${SPIN[tick % 4]} Đang chờ đăng nhập muse.ai${waitingProfile ? ` trong ${waitingProfile.browser} · ${waitingProfile.name}` : ""}…`}
            </text>
            <text fg={theme.textMuted} wrapMode="word" selectable={false}>
              Đăng nhập xong, picker tự import (kiểm tra mỗi 4 giây) hoặc bấm Rescan ngay.
            </text>
            <box flexDirection="row" gap={1}>
              {btn("[R] Rescan", theme.green, () => void ctl.rescanLoginProfiles())}
              {btn("[C] Cancel", theme.red, () => ctl.cancelLoginWait())}
            </box>
          </box>
        ) : null}
        {!waiting && picker.status !== "loading" && !profiles.length && !picker.error ? (
          <text fg={theme.textMuted} marginTop={1} wrapMode="word">
            Không thấy browser profile nào. Đăng nhập muse.ai trong Chrome, rồi Rescan — hoặc dùng ⟳ Import ở sidebar.
          </text>
        ) : null}
        <box flexDirection="column" marginTop={1}>
          {profiles.map((p, i) => {
            const on = i === index && !waiting
            const account = [p.accountAlias ? `@${p.accountAlias}` : "", p.accountLabel]
              .filter(Boolean).join(" ")
            return (
              <box key={p.key} flexDirection="row" gap={1} paddingX={1} flexShrink={0}
                backgroundColor={on ? theme.selection : undefined}
                border={["left"]} borderStyle="heavy" borderColor={on ? theme.link : theme.card}
                onMouseDown={() => {
                  store.set({ loginPicker: { ...picker, index: i } })
                  if (!waiting) void ctl.pickLoginProfile(p.raw)
                }}>
                <text fg={p.loggedIn ? theme.green : theme.yellow} flexShrink={0}
                  attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
                  {p.loggedIn ? "✓" : "○"}
                </text>
                <box flexDirection="column" flexGrow={1} flexShrink={1}>
                  <text fg={theme.text} attributes={TextAttributes.BOLD} wrapMode="none" selectable={false}>
                    {truncate(`${p.browser} · ${p.name}`, Math.max(12, inner - 24))}
                  </text>
                  <text fg={theme.textMuted} wrapMode="none" selectable={false}>
                    {truncate(p.loggedIn
                      ? `đã đăng nhập muse.ai${account ? ` · khớp ${account}` : ""}`
                      : "chưa đăng nhập muse.ai", Math.max(12, inner - 24))}
                  </text>
                </box>
                <text fg={p.loggedIn ? theme.green : theme.link} flexShrink={0}
                  attributes={TextAttributes.BOLD} selectable={false} wrapMode="none">
                  {picker.status === "importing" && on ? "Importing…"
                    : p.loggedIn ? "[↵] Import" : "[↵] Mở để đăng nhập"}
                </text>
              </box>
            )
          })}
        </box>
        <text fg={theme.textFaint} marginTop={1} wrapMode="none" selectable={false}>
          {waiting ? "R Rescan · C Cancel · Esc quay lại danh sách"
            : "↑↓ chọn · ↵ import / mở đăng nhập · R rescan · Esc đóng"}
        </text>
      </box>
    </box>
  )
}

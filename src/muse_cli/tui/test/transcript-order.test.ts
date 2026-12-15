import { describe, expect, test } from "bun:test"
import { buildRows } from "../src/components/Transcript"
import { reconcilePending } from "../src/controller"
import type { Message } from "../src/protocol"
import { mergeMessages, type Pending } from "../src/store"

// Transcript order simulations. Times are minutes after 10:00 on one day;
// an assistant final's at_ms is when it finalized, which can be after the
// user already sent follow-ups (its seq still dates from when it started).
const T = (min: number, sec = 0) => new Date(2026, 0, 1, 10, min, sec).getTime()

const msg = (seq: number, role: "user" | "assistant", text: string, at: number,
             extra: Partial<Message> = {}): Message => ({
  seq, id: `${role}-${seq}`, role, text, at_ms: at, final: true, push: false, files: [], ...extra,
})
const draft = (seq: number, text: string, at: number) =>
  msg(seq, "assistant", text, at, { final: false })
const pend = (text: string, at: number, baseline?: number, extra: Partial<Pending> = {}): Pending => ({
  key: `p-${text}`, text, at_ms: at, baseline, sent: baseline != null, ...extra,
})
const texts = (messages: Message[], pending: Pending[] = [], d?: Message | null) =>
  buildRows(messages, pending, d)
    .filter((r) => r.kind !== "day")
    .map((r) => r.kind === "pending" ? r.p.text : r.kind === "draft" ? `~${r.m.text}` : r.kind === "msg" ? r.m.text : "")

describe("transcript order", () => {
  test("a reply that finalizes after follow-ups sorts below them, not by seq", () => {
    // Reply seq 2 started 10:15, follow-ups sent 10:16, reply final 10:17.
    const all = [
      msg(1, "user", "ask", T(15)),
      msg(2, "assistant", "late final", T(17)),
      msg(3, "user", "follow-up 1", T(16)),
      msg(4, "user", "follow-up 2", T(16, 30)),
    ]
    expect(mergeMessages([], all).map((m) => m.text))
      .toEqual(["ask", "follow-up 1", "follow-up 2", "late final"])
    expect(texts(all)).toEqual(["ask", "follow-up 1", "follow-up 2", "late final"])
    // Poll merges in any grouping, and a reload of the same page, agree.
    const polled = mergeMessages(mergeMessages([all[0]!, all[2]!], [all[3]!]), [all[1]!])
    expect(polled.map((m) => m.text)).toEqual(["ask", "follow-up 1", "follow-up 2", "late final"])
    expect(mergeMessages(polled, all).map((m) => m.seq)).toEqual(polled.map((m) => m.seq))
    expect(mergeMessages(all, [...all].reverse()).map((m) => m.seq))
      .toEqual([1, 3, 4, 2])
  })

  test("a poll that updates at_ms to the finalize time moves the reply once, then stays", () => {
    const started = msg(2, "assistant", "reply", T(15))
    const followUp = msg(3, "user", "follow-up", T(16))
    let list = mergeMessages([msg(1, "user", "ask", T(15))], [started, followUp])
    expect(list.map((m) => m.text)).toEqual(["ask", "reply", "follow-up"])
    list = mergeMessages(list, [msg(2, "assistant", "reply", T(17))])
    expect(list.map((m) => m.text)).toEqual(["ask", "follow-up", "reply"])
    // Re-polling the same data (or a copy that lost at_ms) does not flip it back.
    list = mergeMessages(list, [msg(2, "assistant", "reply", T(17)), followUp])
    expect(list.map((m) => m.text)).toEqual(["ask", "follow-up", "reply"])
    list = mergeMessages(list, [msg(2, "assistant", "reply", 0)])
    expect(list.map((m) => m.text)).toEqual(["ask", "follow-up", "reply"])
    expect(list.find((m) => m.seq === 2)!.at_ms).toBe(T(17))
  })

  test("messages without at_ms keep their seq neighbourhood instead of jumping to the head", () => {
    const all = [
      msg(1, "user", "one", T(0)),
      msg(2, "assistant", "two", 0),
      msg(3, "user", "three", T(5)),
      msg(4, "assistant", "four", 0),
    ]
    expect(texts(all)).toEqual(["one", "two", "three", "four"])
    // Leading unknowns borrow the first known time and stay in seq order.
    const leading = [
      msg(1, "user", "one", 0),
      msg(2, "assistant", "two", 0),
      msg(3, "user", "three", T(5)),
      msg(4, "assistant", "four", T(6)),
    ]
    expect(texts(leading)).toEqual(["one", "two", "three", "four"])
    // No timestamps at all: plain seq order, whatever the input order.
    const none = [msg(3, "user", "three", 0), msg(1, "user", "one", 0), msg(2, "assistant", "two", 0)]
    expect(mergeMessages([], none).map((m) => m.text)).toEqual(["one", "two", "three"])
    // A final with no at_ms between timed follow-ups falls back to seq place.
    const gap = [
      msg(1, "user", "ask", T(15)),
      msg(2, "assistant", "final, no time", 0),
      msg(3, "user", "follow-up", T(16)),
    ]
    expect(texts(gap)).toEqual(["ask", "final, no time", "follow-up"])
  })

  test("pending follow-up sits before the previous final and before its own reply", () => {
    const ask = msg(1, "user", "ask", T(15))
    const prevFinal = msg(2, "assistant", "prev final", T(17))
    const followUp = pend("follow-up", T(16), 2)
    expect(texts([ask, prevFinal], [followUp])).toEqual(["ask", "follow-up", "prev final"])
    // Its own reply lands (echo still missing): bubble stays above both finals.
    const ownReply = msg(4, "assistant", "own reply", T(18))
    expect(texts([ask, prevFinal, ownReply], [followUp]))
      .toEqual(["ask", "follow-up", "prev final", "own reply"])
    // Own reply whose at_ms lags the local send clock (skew / missing):
    // seq past the baseline still puts the bubble above it.
    const skewed = msg(4, "assistant", "own reply", T(15, 30))
    expect(texts([ask, skewed], [followUp])).toEqual(["ask", "follow-up", "own reply"])
    const timeless = msg(4, "assistant", "own reply", 0)
    expect(texts([ask, timeless], [followUp])).toEqual(["ask", "follow-up", "own reply"])
  })

  test("two sends in a row keep order through interleaved replies and echoes", () => {
    const base = [msg(1, "user", "ask", T(0)), msg(2, "assistant", "answer", T(1))]
    const p1 = pend("first", T(2), 2)
    const p2 = pend("second", T(3), 2)
    const reply1 = msg(5, "assistant", "reply 1", T(4))
    expect(texts(base, [p1, p2])).toEqual(["ask", "answer", "first", "second"])
    expect(texts([...base, reply1], [p1, p2]))
      .toEqual(["ask", "answer", "first", "second", "reply 1"])
    // Echo of the first reconciles only its bubble; the second bubble
    // must not jump above that echo.
    const echo1 = msg(3, "user", "first", T(2))
    const afterEcho1 = reconcilePending([p1, p2], [echo1])
    expect(afterEcho1.map((p) => p.text)).toEqual(["second"])
    expect(texts([...base, echo1, reply1], afterEcho1))
      .toEqual(["ask", "answer", "first", "second", "reply 1"])
    const echo2 = msg(4, "user", "second", T(3))
    const afterEcho2 = reconcilePending(afterEcho1, [echo2])
    expect(afterEcho2).toEqual([])
    const reply2 = msg(6, "assistant", "reply 2", T(5))
    expect(texts([...base, echo1, echo2, reply1, reply2], afterEcho2))
      .toEqual(["ask", "answer", "first", "second", "reply 1", "reply 2"])
  })

  test("a reply that finalizes between two sends stays between them", () => {
    const base = [msg(1, "user", "ask", T(0)), msg(2, "assistant", "answer", T(1))]
    const echo1 = msg(3, "user", "first", T(2))
    const reply1 = msg(4, "assistant", "reply 1", T(2, 30))
    // Second send's baseline is fresh: it already covers reply 1's seq.
    const p2 = pend("second", T(3), 4)
    expect(texts([...base, echo1, reply1], [p2]))
      .toEqual(["ask", "answer", "first", "reply 1", "second"])
  })

  test("a late echo reconciles into the pending bubble's slot", () => {
    const ask = msg(1, "user", "ask", T(15))
    const prevFinal = msg(2, "assistant", "prev final", T(17))
    const followUp = pend("follow-up", T(16), 2)
    expect(texts([ask, prevFinal], [followUp])).toEqual(["ask", "follow-up", "prev final"])
    // Echo arrives after the previous final already landed.
    const echo = msg(3, "user", "follow-up", T(16))
    const pending = reconcilePending([followUp], [echo])
    expect(pending).toEqual([])
    expect(texts(mergeMessages([ask, prevFinal], [echo]), pending))
      .toEqual(["ask", "follow-up", "prev final"])
    // Or before it: same slot either way once the final merges in.
    expect(texts(mergeMessages([ask, echo], [prevFinal]), pending))
      .toEqual(["ask", "follow-up", "prev final"])
  })

  test("a failed bubble stays at its send point, not glued to the end", () => {
    const all = [
      msg(1, "user", "ask", T(15)),
      msg(2, "assistant", "prev final", T(17)),
      msg(3, "user", "later send", T(18)),
      msg(4, "assistant", "later reply", T(19)),
    ]
    const failed = pend("never sent", T(16), undefined, { failed: true, sent: false, after_seq: 1 })
    expect(texts(all, [failed]))
      .toEqual(["ask", "never sent", "prev final", "later send", "later reply"])
  })

  test("draft before its echo sits below the pending bubble, then below the echo", () => {
    const base = [msg(1, "user", "ask", T(0)), msg(2, "assistant", "answer", T(1))]
    const p = pend("next ask", T(2), 2)
    const d = draft(4, "streaming", T(2, 30))
    expect(texts(base, [p], d)).toEqual(["ask", "answer", "next ask", "~streaming"])
    const echo = msg(3, "user", "next ask", T(2))
    expect(texts([...base, echo], reconcilePending([p], [echo]), d))
      .toEqual(["ask", "answer", "next ask", "~streaming"])
    // Finalizing replaces the draft row in place.
    const final = msg(4, "assistant", "streaming", T(3))
    expect(texts([...base, echo, final], [], null))
      .toEqual(["ask", "answer", "next ask", "streaming"])
    // A stale draft beside its final never draws twice.
    expect(texts([...base, echo, final], [], d))
      .toEqual(["ask", "answer", "next ask", "streaming"])
  })

  test("previous turn's draft stays above follow-up bubbles; its final drops below them", () => {
    const ask = msg(1, "user", "ask", T(15))
    const d = draft(2, "streaming", T(16, 50))
    const p1 = pend("follow-up 1", T(16), 2)
    const p2 = pend("follow-up 2", T(16, 20), 2)
    expect(texts([ask], [p1], d)).toEqual(["ask", "~streaming", "follow-up 1"])
    expect(texts([ask], [p1, p2], d)).toEqual(["ask", "~streaming", "follow-up 1", "follow-up 2"])
    // Follow-up echo lands while the draft still streams: same place.
    const echo1 = msg(3, "user", "follow-up 1", T(16))
    expect(texts([ask, echo1], reconcilePending([p1, p2], [echo1]), d))
      .toEqual(["ask", "~streaming", "follow-up 1", "follow-up 2"])
    // The draft finalizes at 10:17: the final belongs below the
    // follow-ups it finished after, bubbles and echoes alike.
    const final = msg(2, "assistant", "streaming", T(17))
    expect(texts([ask, final], [p1, p2], null))
      .toEqual(["ask", "follow-up 1", "follow-up 2", "streaming"])
    const echo2 = msg(4, "user", "follow-up 2", T(16, 20))
    const pending = reconcilePending([p1, p2], [echo1, echo2])
    expect(texts([ask, final, echo1, echo2], pending, null))
      .toEqual(["ask", "follow-up 1", "follow-up 2", "streaming"])
  })

  test("draft, follow-up pending and a late previous final all keep their places", () => {
    // Turn 0's final lands 10:17, turn 1's draft streams, follow-up
    // sent 10:16: draft above the bubble, bubble above the late final.
    const all = [
      msg(1, "user", "ask 0", T(0)),
      msg(2, "assistant", "final 0", T(17)),
      msg(3, "user", "ask 1", T(15)),
    ]
    const d = draft(4, "streaming 1", T(16, 50))
    const p = pend("follow-up", T(16), 4)
    expect(texts(all, [p], d))
      .toEqual(["ask 0", "ask 1", "~streaming 1", "follow-up", "final 0"])
    // Without the follow-up the draft simply streams at the end.
    expect(texts(all, [], d))
      .toEqual(["ask 0", "ask 1", "final 0", "~streaming 1"])
  })

  test("poll merge and reload keep pending and draft rows put", () => {
    const page = [
      msg(1, "user", "ask", T(15)),
      msg(2, "assistant", "prev final", T(17)),
      msg(3, "user", "follow-up", T(16)),
    ]
    const p = pend("another follow-up", T(16, 30), 5)
    const d = draft(5, "streaming", T(16, 55))
    const want = ["ask", "follow-up", "~streaming", "another follow-up", "prev final"]
    // Draft seq 5 anchors after the follow-up (its turn's user message).
    let list = mergeMessages([], page)
    expect(texts(list, [p], d)).toEqual(want)
    list = mergeMessages(list, page) // poll: same page again
    expect(texts(list, [p], d)).toEqual(want)
    list = mergeMessages([], [...page].reverse()) // reload from scratch
    expect(texts(list, [p], d)).toEqual(want)
  })
})

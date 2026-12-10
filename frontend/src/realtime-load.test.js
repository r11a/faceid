import { afterEach, expect, test, vi } from "vitest";

vi.stubGlobal("window", { location: { pathname: "/" } });
const { subscribeRealtime } = await import("./realtime.js");
afterEach(() => { vi.useRealTimers(); });

test("continuous recognition writes keep visual refreshes bounded without delaying alerts", () => {
  vi.useFakeTimers();
  let stream;
  vi.stubGlobal("EventSource", class {
    constructor() { stream = this; this.close = vi.fn(); }
    addEventListener(_, listener) { this.listener = listener; }
  });
  const visual = vi.fn(), alert = vi.fn();
  const stopVisual = subscribeRealtime(visual);
  const stopAlert = subscribeRealtime(alert, { immediate: true });
  try {
    for (let i = 0; i < 100; i++) {
      stream.listener();
      expect(alert).toHaveBeenCalledTimes(i + 1);
      vi.advanceTimersByTime(100);
    }
    expect(visual).toHaveBeenCalledTimes(10);
    // A quiet final update still arrives, and a cancelled timer never refreshes.
    stream.listener();
    vi.advanceTimersByTime(999);
    expect(visual).toHaveBeenCalledTimes(10);
    vi.advanceTimersByTime(1);
    expect(visual).toHaveBeenCalledTimes(11);
    stream.listener();
  } finally { stopVisual(); stopAlert(); }
  vi.advanceTimersByTime(1000);
  expect(visual).toHaveBeenCalledTimes(11);
  expect(stream.close).toHaveBeenCalledOnce();
});

import { afterEach, expect, test, vi } from "vitest";

vi.stubGlobal("window", { location: { pathname: "/" } });
const { subscribeRealtime } = await import("./realtime.js");
const { createResourceLoader, resourceState, eventImageUrl } = await import("./hooks.js");
afterEach(() => { vi.useRealTimers(); });

test("native evidence URLs change on revision while legacy event URLs stay stable", () => {
  expect(eventImageUrl({ event_id: "faceid-door/1", updated_ts: 100.25 })).toBe("api/activity/faceid-door%2F1/image?faceid_version=100.25");
  expect(eventImageUrl({ event_id: "faceid-door/1", updated_ts: 101 })).toBe("api/activity/faceid-door%2F1/image?faceid_version=101");
  // 7.6.9: FaceID-woken cameras. A clearer picture may replace the first one.
  expect(eventImageUrl({ event_id: "native-door-1", updated_ts: 101 })).toBe("api/activity/native-door-1/image?faceid_version=101");
  expect(eventImageUrl({ event_id: "native-door-1", updated_ts: 101 }, { original: true })).toBe("api/activity/native-door-1/image?original=true&faceid_version=101");
  for (const updated_ts of [100, 101]) {
    expect(eventImageUrl({ event_id: "legacy/1", updated_ts })).toBe("api/activity/legacy%2F1/image");
    expect(eventImageUrl({ event_id: "legacy/1", updated_ts, image: "api/faces/sample/s1/image?crop=1#face" })).toBe("api/faces/sample/s1/image?crop=1#face");
  }
});

test("image revisions preserve explicit image paths, existing queries and fragments", () => {
  expect(eventImageUrl({ event_id: "faceid-1", updated_ts: 3, image: "api/faces/sample/s1/image?crop=1#face" })).toBe("api/faces/sample/s1/image?crop=1&faceid_version=3#face");
  for (const image of ["data:image/jpeg;base64,abc", "blob:https://host/image"]) {
    expect(eventImageUrl({ event_id: "faceid-1", updated_ts: 3, image })).toBe(image);
  }
});

test("missing or invalid revisions do not add unstable image versions", () => {
  for (const updated_ts of [undefined, null, "", NaN, Infinity]) {
    expect(eventImageUrl({ event_id: "faceid-1", updated_ts })).toBe("api/activity/faceid-1/image");
  }
  expect(eventImageUrl({})).toBe("");
  expect(eventImageUrl({ image: "existing.jpg" })).toBe("existing.jpg");
});

test("event thumbnails preserve native revisions, queries and fragments", () => {
  const event = { event_id: "faceid-door/1", updated_ts: 100.25 };
  expect(eventImageUrl(event, { thumbnail: true })).toBe("api/activity/faceid-door%2F1/image?thumbnail=true&faceid_version=100.25");
  expect(eventImageUrl({ ...event, image: "api/activity/faceid-door%2F1/image?crop=1#face" }, { thumbnail: true }))
    .toBe("api/activity/faceid-door%2F1/image?crop=1&thumbnail=true&faceid_version=100.25#face");
  expect(eventImageUrl({ event_id: "legacy/1" }, { thumbnail: true })).toBe("api/activity/legacy%2F1/image?thumbnail=true");
  expect(eventImageUrl(event)).toBe("api/activity/faceid-door%2F1/image?faceid_version=100.25");
});

test("thumbnail requests retain supplied face crops and unrelated images", () => {
  const images = [
    ["api/faces/sample/s1/image?crop=1#face", "api/faces/sample/s1/image?crop=1&faceid_version=3#face"],
    ["api/faces/images/s1", "api/faces/images/s1?faceid_version=3"],
    ["media/persons/alice/face.jpg", "media/persons/alice/face.jpg?faceid_version=3"],
    ["data:image/jpeg;base64,abc", "data:image/jpeg;base64,abc"],
    ["blob:https://host/image", "blob:https://host/image"],
  ];
  for (const [image, expected] of images) {
    const event = { event_id: "faceid-1", updated_ts: 3, image };
    expect(eventImageUrl(event, { thumbnail: true })).toBe(expected);
  }
  expect(eventImageUrl({}, { thumbnail: true })).toBe("");
});

test("consumers share a stream and coalesce bursts until final unsubscribe", () => {
  vi.useFakeTimers();
  const streams = [];
  vi.stubGlobal("EventSource", class {
    constructor() { this.close = vi.fn(); streams.push(this); }
    addEventListener(_, listener) { this.listener = listener; }
  });
  const one = vi.fn(), two = vi.fn();
  const stopOne = subscribeRealtime(one), stopTwo = subscribeRealtime(two);
  expect(streams).toHaveLength(1);
  streams[0].listener(); streams[0].listener();
  vi.advanceTimersByTime(1100);
  expect(one).toHaveBeenCalledTimes(1); expect(two).toHaveBeenCalledTimes(1);
  stopOne(); expect(streams[0].close).not.toHaveBeenCalled();
  stopTwo(); expect(streams[0].close).toHaveBeenCalledTimes(1);
});

test("overlapping requests abort old requests and ignore stale and disposed results", async () => {
  const pending = [];
  const fetcher = (path, options) => new Promise(resolve => pending.push({ resolve, signal: options.signal }));
  const update = vi.fn();
  const loader = createResourceLoader("dashboard", update, fetcher);
  const first = loader.load(), second = loader.load();
  expect(pending[0].signal.aborted).toBe(true);
  pending[1].resolve({ value: "new" }); await second;
  pending[0].resolve({ value: "old" }); await first;
  expect(update).toHaveBeenLastCalledWith({ data: { value: "new" }, error: null, loading: false });
  const third = loader.load(); loader.dispose();
  const calls = update.mock.calls.length;
  pending[2].resolve({ value: "disposed" }); await third;
  expect(update).toHaveBeenCalledTimes(calls);
});

test("invalidation during a slow request allows it to finish then refreshes once", async () => {
  const pending = [];
  const fetcher = () => new Promise(resolve => pending.push(resolve));
  const update = vi.fn();
  const loader = createResourceLoader("dashboard", update, fetcher);
  const first = loader.load(false);
  loader.load(false); loader.load(false);
  expect(pending).toHaveLength(1);
  pending[0]({ value: "first" }); await first;
  expect(update).toHaveBeenCalledWith({ data: { value: "first" }, error: null, loading: false });
  expect(pending).toHaveLength(2);
  loader.dispose(); pending[1]({ value: "last" });
});
test("a pending retry does not present stale successful data as current after an outage", async () => {
  const error = new Error('offline');
  let state = { data: { results: ['earlier success'] }, loading: false, error };
  let resolve;
  const loader = createResourceLoader('setup/walk-test', update => { state = typeof update === 'function' ? update(state) : update; },
    () => new Promise(done => { resolve = done; }));
  const pending = loader.load();
  expect(state.error).toBe(error);
  resolve({ results: [] }); await pending;
  expect(state.error).toBe(null);
  expect(state.data.results).toEqual([]);
});

test("a path or enabled change hides the previous person's data before effects run", () => {
  const state = { path: "faces/timeline?person=alice", enabled: true, data: { events: ["alice"] }, loading: false, error: null };
  expect(resourceState(state, "faces/timeline?person=bob", true)).toEqual({ data: null, error: null, loading: true });
  expect(resourceState(state, state.path, false)).toEqual({ data: null, error: null, loading: false });
  expect(resourceState(state, state.path, true).data.events).toEqual(["alice"]);
});


test("alert subscribers react immediately while visual refreshes stay coalesced", () => {
  vi.useFakeTimers();
  let stream;
  vi.stubGlobal("EventSource", class {
    constructor() { stream = this; this.close = vi.fn(); }
    addEventListener(_, listener) { this.listener = listener; }
  });
  const alert = vi.fn(), visual = vi.fn();
  const stopAlert = subscribeRealtime(alert, { immediate: true });
  const stopVisual = subscribeRealtime(visual);
  stream.listener();
  expect(alert).toHaveBeenCalledOnce(); expect(visual).not.toHaveBeenCalled();
  vi.advanceTimersByTime(1000);
  expect(alert).toHaveBeenCalledOnce(); expect(visual).toHaveBeenCalledOnce();
  stopAlert(); stopVisual();
});

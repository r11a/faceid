import React from "react";
import { act, create } from "react-test-renderer";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const { api } = vi.hoisted(() => ({ api: vi.fn() }));
vi.mock("./api.js", () => ({ api }));
vi.mock("./realtime.js", () => ({ subscribeRealtime: () => () => {} }));
import { useResource } from "./hooks.js";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let page, renderer;
const Probe = () => { useResource("x", { poll: 5000 }); return null; };

beforeEach(() => {
  vi.useFakeTimers();
  const heard = new Set();
  page = { hidden: false, heard, addEventListener: (_, f) => heard.add(f), removeEventListener: (_, f) => heard.delete(f) };
  vi.stubGlobal("document", page);
  vi.stubGlobal("window", { setInterval: globalThis.setInterval, clearInterval: globalThis.clearInterval });
  api.mockReset().mockResolvedValue({});
});
afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers(); });

it("asks nothing while the page is hidden and catches up when it is shown", async () => {
  await act(async () => { renderer = create(<Probe />); });
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(api).toHaveBeenCalledTimes(3);
  page.hidden = true;
  await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
  expect(api).toHaveBeenCalledTimes(3);
  page.hidden = false;
  await act(async () => { page.heard.forEach(f => f()); });
  expect(api).toHaveBeenCalledTimes(4);
  await act(() => renderer.unmount());
  expect(page.heard.size).toBe(0);
});

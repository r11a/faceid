import React from "react";
import { act, create } from "react-test-renderer";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { RecorderPanel } from "./RecorderPanel.jsx";

const { api, resource } = vi.hoisted(() => ({ api: vi.fn(), resource: { reload: vi.fn(), setData: vi.fn() } }));
vi.mock("../api.js", () => ({ api }));
vi.mock("../hooks.js", () => ({ useResource: () => resource }));
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let view;
const text = item => typeof item === "string" ? item : (item.children || []).map(text).join("");
const button = name => view.root.findAllByType("button").find(item => text(item) === name);
const mount = () => act(() => { view = create(<RecorderPanel />); });

beforeEach(() => {
  vi.stubGlobal("window", { location: { hostname: "site.test" } });
  vi.stubGlobal("document", { documentElement: { lang: "en" } });
  vi.clearAllMocks();
  resource.error = null;
  resource.data = { mode: "frigate", running: true, busy: false, storage: { dedicated: true, ready: true,
    total_bytes: 64 * 2 ** 30, free_bytes: 32 * 2 ** 30, root_free_bytes: 12 * 2 ** 30 } };
  api.mockResolvedValue(resource.data);
});
afterEach(async () => { if (view) await act(() => view.unmount()); view = null; vi.unstubAllGlobals(); });

it("opens the local recorder over HTTPS and requires confirmation to stop", async () => {
  await mount();
  expect(view.root.findByType("a").props.href).toBe("https://site.test:8971/");
  expect(text(view.root)).toContain("32 / 64 GiB");
  await act(() => button("Stop Frigate").props.onClick());
  expect(text(view.root)).toContain("Recognition".toLowerCase());
  expect(api).not.toHaveBeenCalled();
  await act(async () => button("Confirm").props.onClick());
  expect(api).toHaveBeenCalledWith("recorder", { method: "POST", headers: { "X-FaceID-Setup": "1" }, body: '{"action":"stop"}' });
});

it("retains the current mode when an external switch is cancelled", async () => {
  await mount();
  await act(() => view.root.findByType("select").props.onChange({ target: { value: "external" } }));
  await act(() => button("Cancel").props.onClick());
  expect(api).not.toHaveBeenCalled();
  expect(view.root.findByType("select").props.value).toBe("frigate");
});

it("keeps Frigate stopped when the recording disk is missing", async () => {
  Object.assign(resource.data, { mode: "external", running: false });
  Object.assign(resource.data.storage, { ready: false, reason: "mount_missing" });
  await mount();
  expect(view.root.findAllByType("a")).toHaveLength(0);
  await act(() => view.root.findByType("select").props.onChange({ target: { value: "frigate" } }));
  expect(button("Confirm").props.disabled).toBe(true);
  expect(text(view.root)).toContain("Mount it before starting");
});

it("withholds stale controls if the helper cannot report status", async () => {
  resource.error = new Error("unavailable");
  await mount();
  expect(view.root.findAllByType("select")).toHaveLength(0);
  expect(view.root.findAllByType("a")).toHaveLength(0);
  expect(button("Refresh")).toBeTruthy();
});

it("reports a failed background command from the refreshed status", async () => {
  resource.data.last_error = "recorder_operation_failed";
  await mount();
  expect(text(view.root.findByProps({ role: "alert" }))).toContain("last recorder action failed");
});

it("pauses status polling on gateway failure until the operator refreshes", async () => {
  vi.useFakeTimers();
  try {
    resource.data = null;
    resource.error = Object.assign(new Error("gateway"), { status: 502 });
    await mount();
    expect(text(view.root)).toContain("Recorder status unavailable. (HTTP 502)");
    await act(() => vi.advanceTimersByTime(20000));
    expect(resource.reload).not.toHaveBeenCalled();
    await act(() => button("Refresh").props.onClick());
    expect(resource.reload).toHaveBeenCalledTimes(1);
    expect(api).not.toHaveBeenCalled();
  } finally { vi.useRealTimers(); }
});

it("reports failed provisioning without retrying activation or showing the recorder link", async () => {
  resource.data.last_error = "frigate_config_rejected";
  Object.assign(resource.data, { mode: "external", running: false });
  await mount();
  expect(text(view.root)).toContain("Frigate configuration validation failed");
  expect(button("Refresh")).toBeTruthy();
  expect(view.root.findAllByType("a")).toHaveLength(0);
  expect(api).not.toHaveBeenCalled();
});

it("allows an explicit confirmed retry for an unsuccessful external-mode reload", async () => {
  Object.assign(resource.data, { mode: "external", running: false, last_error: "faceid_reload_failed" });
  await mount();
  await act(() => button("Retry recorder mode change").props.onClick());
  expect(api).not.toHaveBeenCalled();
  await act(async () => button("Confirm").props.onClick());
  expect(api).toHaveBeenCalledOnce();
  expect(JSON.parse(api.mock.calls[0][1].body)).toEqual({ action: "external" });
});

it("confirms an optional capacity as decimal GB and rejects shrinking", async () => {
  Object.assign(resource.data, { running: false, desired_running: false, cap_gb: 20 });
  await mount();
  await act(() => button("Increase limit").props.onClick());
  const input = view.root.findByType("input");
  for (const value of ["", "10", "20", "30.5", "100001"]) {
    await act(() => input.props.onChange({ target: { value } }));
    expect(button("Confirm allocation").props.disabled).toBe(true);
  }
  await act(() => input.props.onChange({ target: { value: "30" } }));
  expect(api).not.toHaveBeenCalled();
  await act(async () => button("Confirm allocation").props.onClick());
  expect(api).toHaveBeenCalledWith("recorder", { method: "POST", headers: { "X-FaceID-Setup": "1" }, body: '{"action":"cap","cap_gb":30}' });
});

it("holds capacity changes until a desired start has been stopped", async () => {
  Object.assign(resource.data, { running: false, desired_running: true });
  await mount();
  expect(button("Stop Frigate")).toBeTruthy();
  expect(button("Set limit").props.disabled).toBe(true);
});

it("shows an actionable quota error and migration backup status", async () => {
  Object.assign(resource.data, { last_error: "cap_no_space", previous_media_backup: true });
  await mount();
  expect(text(view.root.findByProps({ role: "alert" }))).toContain("system reserve");
  expect(text(view.root)).toContain("Verify playback");
});
const embedded = () => { window.location.pathname = "/faceid/"; };
const respond = (status, body, redirected = false) => Promise.resolve({
  status, ok: status === 200, redirected, headers: { get: () => "text/html" }, text: () => Promise.resolve(body)
});

it("uses the Access1 path when it serves the packaged Frigate page", async () => {
  embedded();
  const check = vi.fn(() => respond(200, '<title>Frigate</title><script src="/frigate/assets/index.js">'));
  vi.stubGlobal("fetch", check);
  await mount();
  expect(check).toHaveBeenCalledWith("/frigate/", expect.objectContaining({ mode: "same-origin", credentials: "same-origin" }));
  expect(view.root.findByType("a").props.href).toBe("/frigate/");
  expect(text(view.root)).toContain("Frigate account");
});

it.each([[404, ""], [200, "<title>Access1</title>"]])("offers an explicit direct link when the Access1 route is absent (%s)", async (code, body) => {
  embedded();
  vi.stubGlobal("fetch", () => respond(code, body));
  await mount();
  expect(view.root.findByType("a").props.href).toBe("https://site.test:8971/");
  expect(text(view.root)).toContain("no Frigate proxy");
});

it.each([401, 403])("keeps authorization responses on the Access1 origin (%s)", async status => {
  embedded();
  vi.stubGlobal("fetch", () => respond(status, ""));
  await mount();
  expect(view.root.findByType("a").props.href).toBe("/frigate/");
});

it("retains the Access1 route on transient proxy failure and allows retry", async () => {
  embedded();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(await respond(502, "")).mockResolvedValueOnce(await respond(200, '<title>Frigate</title><script src="/frigate/assets/index.js">')));
  await mount();
  expect(view.root.findAllByType("a")).toHaveLength(0);
  await act(async () => button("Retry").props.onClick());
  expect(view.root.findByType("a").props.href).toBe("/frigate/");
});

it("requires explicit verification and confirmation before removing original media", async () => {
  resource.data.previous_media_backup = true;
  await mount();
  await act(() => button("Remove original copy").props.onClick());
  expect(button("Permanently delete original copy").props.disabled).toBe(true);
  await act(() => view.root.findByType("input").props.onChange({ target: { checked: true } }));
  await act(() => button("Cancel").props.onClick());
  await act(() => button("Remove original copy").props.onClick());
  expect(button("Permanently delete original copy").props.disabled).toBe(true);
  expect(api).not.toHaveBeenCalled();
  await act(() => view.root.findByType("input").props.onChange({ target: { checked: true } }));
  await act(async () => button("Permanently delete original copy").props.onClick());
  expect(JSON.parse(api.mock.calls[0][1].body)).toEqual({ action: "remove_original", playback_verified: true });
});

import React from "react";
import { act, create } from "react-test-renderer";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { SetupPage } from "./Setup.jsx";

// 7.2.2-S5.0: the standalone network camera search inside the 7.2.x setup page.
const { api, resources } = vi.hoisted(() => ({ api: vi.fn(), resources: {} }));
vi.mock("../api.js", () => ({ api, assetUrl: path => `/${path}` }));
vi.mock("../hooks.js", () => ({ useResource: path => resources[path] }));
vi.mock("../ui.jsx", async original => ({ ...(await original()), useToast: () => vi.fn() }));
vi.mock("./Security.jsx", () => ({ LiveFrame: "mock-live-frame", IntercomPage: "mock-intercom-check" }));
vi.mock("./CameraCheck.jsx", () => ({ CameraCheck: "mock-camera-check" }));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let renderer;
const text = node => typeof node === "string" ? node : (node.children || []).map(text).join("");
// Only enabled buttons: a disabled one would never be clicked.
const button = name => renderer.root.findAllByType("button").find(node => !node.props.disabled && text(node).includes(name));
const site = () => renderer.root.find(node => node.props.className === "verify-box site-cameras");
const inputs = predicate => site().findAll(node => node.type === "input" && predicate(node.props));
const click = async name => { await act(async () => { await button(name).props.onClick(); }); };
const resource = data => ({ data, loading: false, error: null, reload: vi.fn() });
const navigate = vi.fn();

const noFrigate = { url: "", configured: false, reachable: false, verify_tls: true, topic_prefix: null, topic_prefix_matches: true,
  username_set: false, password_set: false, cameras: [] };
const discovery = (system, frigate = noFrigate) => ({ system: { gpu_device: false, backend: "openvino_cpu", ...system },
  mqtt: { host: "", port: 1883, configured: false, user_set: false, password_set: false }, frigate, manual_fallback: true });

beforeEach(() => {
  vi.stubGlobal("location", { hash: "#/setup" }); navigate.mockReset(); api.mockReset().mockResolvedValue({});
  Object.assign(resources, {
    "setup/status": resource({ state: "fresh", cameras: [], rollback_available: false, setup_mode: [] }),
    "setup/discover": resource(discovery({ edition: "standalone", recorder: "external" })),
    "cameras/studio?days=7": resource({ cameras: [] }),
    "setup/walk-test": resource({ active: false, camera: null, results: [] }),
    "setup/readiness": resource({ can_finish: true, cameras: [], blockers: [] }),
    "setup/native": resource({ direct_cameras: [], running: true, triggers: {}, wakeup: {} }),
  });
});
afterEach(async () => { if (renderer) await act(() => renderer.unmount()); renderer = null; });

it("standalone with an external NVR: no Frigate/MQTT step, and the search opens on a site without cameras", async () => {
  await act(async () => { renderer = create(<SetupPage navigate={navigate} />); });
  const page = text(renderer.root);
  expect(page).toContain("מקליט חיצוני");
  expect(page).not.toContain("שמירת חיבור");
  expect(page).toContain("חיפוש מצלמות ברשת");
  // The external NVR records: channels go to FaceID only, no "add to Frigate".
  expect(page).not.toContain("הוסף ל־Frigate");
});

it("a checked NVR channel becomes a FaceID-only camera and opens its camera check", async () => {
  api.mockImplementation(async path => {
    if (path === "setup/site/scan") return { devices: [{ ip: "10.0.0.160", name: "NVR", onvif: true }] };
    if (path === "setup/site/check") return { ok: true, manufacturer: "Hikvision", channels: [
      { candidate: "k1", channel: 1, label: "", streams: { main: { width: 1920, height: 1080, codec: "h264", fps: 25 }, sub: null } }] };
    if (path === "setup/site/native") return { camera: "nvr_10_0_0_160_ch1" };
    return {};
  });
  await act(async () => { renderer = create(<SetupPage navigate={navigate} />); });
  await click("חיפוש מצלמות ברשת");
  const password = inputs(props => props.type === "password")[0];
  await act(async () => { password.props.onChange({ target: { value: "nvr-password" } }); });
  await click("בדיקה");
  const check = api.mock.calls.find(([path]) => path === "setup/site/check");
  expect(JSON.parse(check[1].body)).toMatchObject({ ip: "10.0.0.160", channel: 1, username: "admin", password: "nvr-password" });
  await click("FaceID בלבד (המקליט מקליט)");
  const added = api.mock.calls.find(([path]) => path === "setup/site/native");
  expect(JSON.parse(added[1].body)).toEqual({ candidate: "k1" });
  expect(added[1].headers["X-FaceID-Setup"]).toBe("1");
  expect(navigate).toHaveBeenCalledWith("setup?camera=nvr_10_0_0_160_ch1");
});

it("standalone with Frigate: a checked channel can be added to Frigate as the door camera", async () => {
  resources["setup/discover"] = resource({ ...discovery({ edition: "standalone", recorder: "frigate" },
    { ...noFrigate, url: "https://127.0.0.1:8971", configured: true, reachable: true, cameras: [] }),
    mqtt: { host: "127.0.0.1", port: 1883, configured: true, user_set: false, password_set: false } });
  api.mockImplementation(async path => {
    if (path === "setup/site/storage") return { storage: { free_gb: 40, total_gb: 60 } };
    if (path === "setup/site/check") return { ok: true, channels: [
      { candidate: "k2", channel: 1, label: "Door", streams: { main: { width: 2560, height: 1440, codec: "h264", fps: 20 },
        sub: { width: 640, height: 360, codec: "h264", fps: 10 } } }] };
    if (path === "setup/site/apply") return { state: "saving", cameras: { Door: "pending" }, doors: ["Door"] };
    return {};
  });
  await act(async () => { renderer = create(<SetupPage navigate={navigate} />); });
  expect(text(renderer.root)).toContain("40 GB פנויים");
  const ip = inputs(props => props["aria-label"] === "כתובת IP")[0];
  const password = inputs(props => props.type === "password")[0];
  await act(async () => { ip.props.onChange({ target: { value: "10.0.0.50" } }); password.props.onChange({ target: { value: "cam-pw" } }); });
  await click("בדיקה");
  const toFrigate = inputs(props => props.type === "checkbox")[0];
  await act(async () => { toFrigate.props.onChange(); });
  const door = inputs(props => props.type === "checkbox")[1];
  await act(async () => { door.props.onChange({ target: { checked: true } }); });
  await click("הוספת 1 מצלמות ל־Frigate");
  const apply = api.mock.calls.find(([path, options]) => path === "setup/site/apply" && options?.method === "POST");
  expect(JSON.parse(apply[1].body)).toEqual({ cameras: [{ candidate: "k2", name: "Door", door: true }], record_mode: "continuous", record_days: 7 });
});

it("the add-on shows no network search", async () => {
  resources["setup/discover"] = resource(discovery({}));
  await act(async () => { renderer = create(<SetupPage navigate={navigate} />); });
  expect(text(renderer.root)).not.toContain("מצלמות ומקליטים ברשת");
  expect(text(renderer.root)).not.toContain("חיפוש מצלמות ברשת");
});

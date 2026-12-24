import React from "react";
import { act, create } from "react-test-renderer";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SetupPage, ViewStep, SiteTransfer, FaceIdCameras, setupApi } from "./Setup.jsx";

const { api, resources } = vi.hoisted(() => ({ api: vi.fn(), resources: {} }));
vi.mock("../api.js", () => ({ api, assetUrl: path => `/${path}` }));
vi.mock("../hooks.js", () => ({ useResource: path => resources[path] }));
vi.mock("../ui.jsx", async original => ({ ...(await original()), useToast: () => vi.fn() }));
vi.mock("./Security.jsx", () => ({ LiveFrame: props => {
  React.useEffect(() => { props.onFrameState?.(true); }, [props.onFrameState, props.refreshKey]);
  return <mock-live-frame {...props} />;
}, IntercomPage: "mock-intercom-check" }));
vi.mock("./Daily.jsx", () => ({ PeoplePage: "mock-people" }));
vi.mock("./Access1.jsx", () => ({ Access1Page: "mock-access1" }));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let renderer;
const text = node => typeof node === "string" ? node : (node.children || []).map(text).join("");
const buttons = () => renderer.root.findAllByType("button");
const button = name => buttons().find(node => text(node).includes(name));
const click = async name => { await act(async () => { await button(name).props.onClick(); }); };
const resource = data => ({ data, loading: false, error: null, reload: vi.fn() });

const discovery = {
  system: { gpu_device: true, backend: "openvino_gpu" },
  mqtt: { host: "core-mosquitto", port: 1883, configured: true, user_set: true, password_set: true },
  frigate: { url: "https://ccab4aaf-frigate:8971", configured: true, reachable: true, verify_tls: false, topic_prefix: "frigate",
    topic_prefix_matches: true, username_set: true, password_set: true,
    cameras: [{ camera: "Enterance", restream: "Enterance", detect: { width: 1280, height: 720 }, used_by_faceid: true, warnings: [] },
      { camera: "Balcony", restream: null, detect: { width: 640, height: 360 }, used_by_faceid: false, warnings: ["no_restream"] }] },
  manual_fallback: false,
};
const status = { state: "migrated", cameras: [{ camera: "Enterance", status: "validated", changes: [] }], rollback_available: false, setup_mode: [] };
const effective = {
  setup_mode: [], connection: { frigate: { url: "https://f" }, mqtt: { host: "core-mosquitto" } },
  engine: { active_backend: "openvino_gpu", native_device: "GPU.0" }, gallery: { persons: 4, reference_photos: 42 },
  access1: { enabled: true, state: "ready" },
  cameras: { Enterance: { enabled: true, box_association: true, decode_source: "global", decode: { gpu_decode: true, decode_width: 1920, decode_step: 3 } },
    Balcony: { enabled: false, box_association: true, decode_source: "global", decode: { gpu_decode: true, decode_width: 1920, decode_step: 3 } } },
};

const navigate = vi.fn();
const mount = async (kind = "setup") => {
  const parts = { setup: <SetupPage navigate={navigate} />, view: <ViewStep discovery={resources["setup/discover"].data} status={status} reload={vi.fn()} reloadStatus={vi.fn()} />,
    transfer: <SiteTransfer reloadStatus={vi.fn()} />, native: <FaceIdCameras frigateCameras={discovery.frigate.cameras} reload={vi.fn()} /> };
  await act(async () => { renderer = create(parts[kind]); });
};
beforeEach(() => {
  vi.stubGlobal("location", { hash: "#/setup" }); navigate.mockReset(); api.mockReset().mockResolvedValue({});
  Object.assign(resources, { "setup/readiness": resource({can_finish:true,blockers:[],cameras:[]}), "setup/status": resource(status), "setup/discover": resource(discovery), "setup/effective": resource(effective),
    "cameras/studio?days=7": resource({ cameras: [{ camera: "Enterance", role: "entry" }] }),
    "setup/walk-test": resource({ active: false, camera: null, results: [] }), health: resource({ persons: 4 }),
    "setup/native": resource({ max_cameras: 2, direct_cameras: ["nvr_ch1"], running: true, triggers: {},
      wakeup: { Enterance: { event_source: "frigate", native_shadow: false, trigger_fps: 4 } } }) });
});
afterEach(async () => { if (renderer) await act(() => renderer.unmount()); renderer = null; });
it("keeps setup writes protected by the setup header", async () => {
  await setupApi("apply", { cameras: {} });
  expect(api).toHaveBeenCalledWith("setup/apply", expect.objectContaining({ headers: { "Content-Type": "application/json", "X-FaceID-Setup": "1" } }));
});
it("opens one camera journey from the camera list", async () => {
  await mount(); await click("הגדרה ובדיקה");
  expect(navigate).toHaveBeenCalledWith("setup?camera=Enterance");
  expect(text(renderer.root)).toContain("מה התפקיד של המצלמה?");
});
it("shows the configured snapshot size and day/night limits without applying a stream", async () => {
  resources["setup/readiness"].data.cameras = [{
    camera: "Enterance", path: "snapshots", restream: "Enterance", ready: true, notes: ["snapshot_path"], blockers: [],
    snapshot_input: { width: 320, height: 240, min_face_px: 24, night_min_face_px: 48 },
  }];
  await mount(); await click("הגדרה ובדיקה");
  const content = text(renderer.root);
  expect(content).toContain("320×240");
  expect(content).toContain("24 פיקסלים ביום ו־48 בלילה");
  expect(content).toContain("מקור גילוי חד יותר");
  expect(content).toContain("יחס התמונה של הזרם הראשי");
  expect(content).not.toContain("המסלול הישן");
  expect(api.mock.calls.some(([path]) => path.endsWith("/use-frigate"))).toBe(false);
});
it("shows the actual liveness minimum on HD snapshots without a low resolution warning", async () => {
  resources["setup/readiness"].data.cameras = [{
    camera: "Enterance", path: "snapshots", ready: true, notes: ["snapshot_path"], blockers: [],
    liveness_mode: "required", snapshot_input: { width: 1920, height: 1080, min_face_px: 28,
      night_min_face_px: 48, minimum_pad_face_px: 64, low_resolution: false },
  }];
  await mount(); await click("הגדרה ובדיקה");
  const content = text(renderer.root);
  expect(content).toContain("1920×1080");
  expect(content).toContain("28 פיקסלים ביום ו־48 בלילה");
  expect(content).toContain("אימות חיות דורש לפחות 64 פיקסלים");
  expect(content).not.toContain("מקור גילוי חד יותר");
  expect(api.mock.calls.some(([path]) => path.endsWith("/use-frigate"))).toBe(false);
});
it("resolves a camera deep link without restarting whole-site setup", async () => {
  location.hash = "#/setup?camera=nvr_ch1"; await mount();
  expect(text(renderer.root)).toContain("nvr_ch1"); expect(text(renderer.root)).toContain("המשך לתמונה");
});
it("waits for saved camera profiles before choosing a role", async () => {
  location.hash = "#/setup?camera=Enterance";
  resources["cameras/studio?days=7"] = { ...resource(null), loading: true };
  await mount();
  expect(text(renderer.root)).not.toContain("המשך לתמונה");
  resources["cameras/studio?days=7"] = resource({ cameras: [{ camera: "Enterance", role: "entry" }] });
  await act(() => renderer.update(<SetupPage navigate={navigate} />));
  expect(renderer.root.findByProps({ "aria-label": "שימוש במצלמה" }).props.value).toBe("entry");
  expect(api).not.toHaveBeenCalled();
});
it("enables a disabled camera only when connecting it for a check", async () => {
  await mount(); expect(api).not.toHaveBeenCalled(); await click("חיבור ובדיקה");
  expect(api).toHaveBeenCalledWith("cameras/Balcony/enabled", { method: "POST", body: JSON.stringify({ enabled: true }) });
  expect(navigate).toHaveBeenCalledWith("setup?camera=Balcony");
});
it("reports invalid camera links without selecting a different camera silently", async () => {
  location.hash = "#/setup?camera=missing"; await mount();
  expect(text(renderer.root)).toContain("המצלמה המבוקשת אינה זמינה"); expect(api).not.toHaveBeenCalled();
});
it("shows the active check and stops its Access1 inhibition explicitly", async () => {
  resources["setup/walk-test"] = resource({ active: true, camera: "Enterance", remaining_seconds: 70, results: [] });
  await mount(); expect(text(renderer.root)).toContain("בקשות ל־Access1 ממצלמה זו מושהות"); await click("עצירת בדיקה");
  expect(api).toHaveBeenCalledWith("setup/walk-test/stop", expect.objectContaining({ method: "POST" }));
});
it("requires an administrator when setup access is refused", async () => {
  resources["setup/status"] = { data: null, loading: false, error: Object.assign(new Error("denied"), { status: 403 }), reload: vi.fn() };
  await mount(); expect(text(renderer.root)).toContain("נדרש מנהל Home Assistant");
});
it("retains advanced stream probing and saves only after applying the recommendation", async () => {
  api.mockImplementation(path => Promise.resolve(path.endsWith("/probe") ? { ok: true, width: 1920, height: 1080, fps: 25, codec: "h264",
    recommendation: { gpu_decode: true, decode_width: 0, decode_step: 3, notes: [] } } : {}));
  await mount("view"); await click("בדיקת הזרם");
  expect(api.mock.calls.some(([p]) => p === "setup/apply")).toBe(false);
  await click("שמור המלצה");
  expect(JSON.parse(api.mock.calls.find(([p]) => p === "setup/apply")[1].body)).toEqual({ cameras: { Enterance: { gpu_decode: true, decode_width: 0, decode_step: 3 } } });
  await click("התמונה נכונה: אשר מצלמה");
  expect(api).toHaveBeenCalledWith("setup/cameras/Enterance/validate", expect.objectContaining({ method: "POST" }));
});
it("retains manual stream settings after an unavailable probe", async () => {
  api.mockImplementation(path => Promise.resolve(path.endsWith("/probe") ? { ok: false, reason: "timeout" } : {}));
  await mount("view"); await click("בדיקת הזרם"); expect(text(renderer.root)).toContain("לא ניתן לבדוק את הזרם (timeout)");
});
it("shows the native multi-person observation without changing the camera's wake-up configuration", async () => {
  const native = resources["setup/native"].data;
  resources["setup/native"] = resource({ ...native, wakeup: { Enterance: { event_source: "native" } },
    triggers: { Enterance: { state: "faces" } } });
  await mount("native");
  expect(text(renderer.root)).toContain("כמה אנשים באזור הדלת, כל אחד בנפרד");
  expect(api).not.toHaveBeenCalled();
});
it("retains source configuration for FaceID-only cameras", async () => {
  await mount("native"); const choice = renderer.root.findByProps({ "aria-label": "התעוררות ב־Enterance" });
  await act(async () => choice.props.onChange({ target: { value: "shadow1" } }));
  expect(api).toHaveBeenCalledWith("setup/cameras/Enterance/wakeup", expect.objectContaining({ body: JSON.stringify({ event_source: "frigate", native_shadow: true, shadow_hours: 1 }) }));
});
it("previews an imported site before making any persistent change", async () => {
  const site = { format: "faceid-site", version: 1, settings: { stream_warm_seconds: 60 }, cameras: {} };
  api.mockImplementation(path => Promise.resolve(path === "setup/import" ? { changes: true, settings: {}, cameras: {}, skipped: [], warnings: [], applied: [] } : {}));
  await mount("transfer");
  await act(async () => renderer.root.findByProps({ type: "file" }).props.onChange({ target: { files: [{ text: async () => JSON.stringify(site) }] } }));
  expect(JSON.parse(api.mock.calls[0][1].body)).toEqual({ site, apply: false });
  await click("החל את השינויים"); expect(JSON.parse(api.mock.calls[1][1].body)).toEqual({ site, apply: true });
});

it("requires explicit acknowledgement before finishing incomplete checks", async () => {
  resources["setup/readiness"] = resource({ can_finish: false, blockers: [{reason:"walk_test_needed", camera:"Enterance"}], cameras:[] });
  await mount();
  expect(button("סיום הגדרה").props.disabled).toBe(true);
  const acknowledgement = renderer.root.findAllByType("input").find(n => n.props.type === "checkbox");
  await act(() => acknowledgement.props.onChange({target:{checked:true}}));
  await click("סיום הגדרה");
  expect(api).toHaveBeenCalledWith("setup/complete", expect.objectContaining({body: JSON.stringify({acknowledge_incomplete:true})}));
});
it.each([true, false])("saves the answer about a nightly backup when setup ends (%s)", async wanted => {
  resources["setup/readiness"] = resource({ can_finish: true, blockers: [], cameras:[] });
  await mount();
  const choice = renderer.root.findAllByType("label").find(n => text(n).includes("גיבוי אוטומטי")).findByType("input");
  expect(choice.props.checked).toBe(true);
  if (!wanted) await act(() => choice.props.onChange({target:{checked:false}}));
  await click("סיום הגדרה");
  expect(api.mock.calls.map(call => call[0])).toEqual(["settings", "setup/complete"]);
  expect(JSON.parse(api.mock.calls[0][1].body)).toEqual({ backup_enabled: wanted });
});
it("does not end setup when the backup answer was not saved", async () => {
  resources["setup/readiness"] = resource({ can_finish: true, blockers: [], cameras:[] });
  api.mockRejectedValueOnce(new Error("disk"));
  await mount(); await click("סיום הגדרה");
  expect(api.mock.calls.map(call => call[0])).toEqual(["settings"]);
});
it("offers both bounded shadow durations", async () => {
  await mount("native");
  const choice = renderer.root.findByProps({"aria-label":"התעוררות ב־Enterance"});
  expect(choice.findAllByType("option").map(n => n.props.value)).toEqual(["frigate","native","shadow1","shadow24"]);
  await act(() => choice.props.onChange({target:{value:"shadow24"}}));
  expect(api).toHaveBeenCalledWith("setup/cameras/Enterance/wakeup", expect.objectContaining({body:JSON.stringify({event_source:"frigate",native_shadow:true,shadow_hours:24})}));
});

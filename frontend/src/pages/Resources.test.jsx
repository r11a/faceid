import React from "react";
import { act, create } from "react-test-renderer";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { activeCameras, coreShare, ResourceDial, ResourcesPage } from "./Resources.jsx";

const { api, resources } = vi.hoisted(() => ({ api: vi.fn(), resources: {} }));
vi.mock("../api.js", () => ({ api, assetUrl: path => `/${path}` }));
vi.mock("../hooks.js", () => ({ useResource: (path, options = {}) => options.enabled === false ? { data: null, loading: false, error: null, reload: vi.fn() } : resources[path] }));
vi.mock("../ui.jsx", async original => ({ ...(await original()), useToast: () => vi.fn() }));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let renderer;
const text = node => typeof node === "string" ? node : (node.children || []).map(text).join("");
const resource = data => ({ data, loading: false, error: null, reload: vi.fn() });
const button = name => renderer.root.findAllByType("button").find(node => text(node).includes(name) || node.props["aria-label"] === name);

const view = {
  cores: 4, faceid_cpu_pct: 120, system_cpu_pct: 41, igpu_busy_pct: 22, faceid_gpu: { render: 9 },
  faceid_other_cpu_pct: 30, other_recognition_ms_per_s: 0,
  cameras: [
    { camera: "Balcony", active: true, state: "streaming", width: 640, height: 360, fps: 5, share_pct: 15, engine_pct: 0, decode_cpu_pct: 10,
      gpu: null, recognition_ms_per_s: 0, consumers: { page: true }, config: { enabled: true, restream: "Balcony", decode: {} } },
    { camera: "Enterance", active: true, state: "streaming", width: 1920, height: 1080, fps: 8, share_pct: 85, engine_pct: 45, decode_cpu_pct: 35,
      gpu: { video: 14 }, recognition_ms_per_s: 450, consumers: { event: true },
      config: { enabled: true, observation_source: "frigate_restream", restream: "Enterance_sub", restream_chosen: "Enterance_sub", decode: { gpu_decode: true, decode_width: 0, decode_step: 3, source: "camera" } } },
    { camera: "Garden", active: false, state: "idle", share_pct: 0, engine_pct: 0, recognition_ms_per_s: 0, consumers: {}, config: { enabled: true } },
  ],
  native_test: null,
};

beforeEach(() => {
  api.mockReset(); api.mockResolvedValue({});
  Object.assign(resources, {
    "ui/preferences": resource({ resource_dial: true }),
    resources: resource(view),
    "resources/native-test": resource({ running: false, rates: [2, 4, 8], max_minutes: 1440, summary: {}, log_available: false }),
  });
});
afterEach(async () => { if (renderer) await act(() => renderer.unmount()); renderer = null; });

describe("resources", () => {
  it("orders active cameras by their share of the work and shares CPU over the cores", () => {
    expect(activeCameras(view).map(camera => camera.camera)).toEqual(["Enterance", "Balcony"]);
    expect(coreShare(120, 4)).toBe(30);
  });

  it("dial shows CPU and GPU and opens the per-camera breakdown", async () => {
    await act(() => { renderer = create(<ResourceDial view={resources.resources} />); });
    expect(text(renderer.root)).toContain("30%");
    expect(text(renderer.root)).toContain("22%");
    await act(async () => { button("פירוט משאבים לפי מצלמה").props.onClick(); });
    const rows = renderer.root.findAllByProps({ className: "resource-dial-row" }).map(text);
    expect(rows[0]).toContain("Enterance");
    expect(rows[0]).toContain("GPU 14%");
    expect(rows[0]).toContain("85%");
  });

  it("draws one ring per active camera, busiest outermost, with an idle track when none is active", async () => {
    await act(() => { renderer = create(<ResourceDial view={resources.resources} />); });
    const arcs = renderer.root.findAll(node => node.type === "circle" && node.props["data-camera"]);
    expect(arcs.map(node => node.props["data-camera"])).toEqual(["Enterance", "Balcony"]);
    expect(arcs[0].props.r).toBeGreaterThan(arcs[1].props.r);
    resources.resources = resource({ ...view, cameras: [] });
    await act(() => { renderer.update(<ResourceDial view={resources.resources} />); });
    expect(renderer.root.findAll(node => node.type === "circle").length).toBe(1);
    expect(renderer.root.findByType("svg").props["aria-label"]).toContain("אין מצלמה פעילה");
  });

  it("keep-open switch posts with the setup header and is off for snapshot cameras", async () => {
    await act(() => { renderer = create(<ResourcesPage />); });
    expect(button("וידאו פתוח תמיד ב־Balcony").props.disabled).toBe(true);
    await act(async () => { await button("וידאו פתוח תמיד ב־Enterance").props.onClick(); });
    expect(api).toHaveBeenCalledWith("cameras/Enterance/keep-open", { method: "POST",
      headers: { "Content-Type": "application/json", "X-FaceID-Setup": "1" }, body: JSON.stringify({ enabled: true }) });
  });

  it("explains the lighting override only on isolated native streams", async () => {
    const camera = view.cameras[1];
    resources.resources = resource({ ...view, cameras: ["local_only","required"].map(mode => ({
      ...camera, camera:mode, config:{...camera.config,event_source:"native",liveness_mode:mode,
        min_face_px:48,night_min_face_px:84}
    })) });
    await act(() => { renderer = create(<ResourcesPage />); });
    expect(text(renderer.root).split("לפי תאורת הפנים")).toHaveLength(2);
  });

  it("page shows a loading state instead of crashing while hidden", async () => {
    resources.resources = { data: null, loading: false, error: null, reload: vi.fn() };
    await act(() => { renderer = create(<ResourcesPage />); });
    expect(text(renderer.root)).toContain("מודד משאבים");
  });

  it("shows the persistent native reader and scopes the shadow switch to Frigate", async () => {
    const camera = view.cameras[1];
    resources.resources = resource({ ...view, cameras: [
      { ...camera, camera: "Native", config: { ...camera.config, event_source: "native" } },
      { ...camera, camera: "Shadow", decoder: "mixed", reader_count: 2,
        config: { ...camera.config, native_shadow: true } },
    ] });
    await act(() => { renderer = create(<ResourcesPage />); });
    expect(button("וידאו פתוח תמיד ב־Native")).toBeUndefined();
    expect(button("וידאו פתוח תמיד ב־Shadow").props.disabled).toBe(false);
    expect(text(renderer.root)).toContain("זרם אירועי Frigate");
    expect(text(renderer.root)).toContain("2 קוראים");
    expect(text(renderer.root)).toContain("GPU ומעבד");
  });

  it("dial is hidden when switched off", async () => {
    resources["ui/preferences"] = resource({ resource_dial: false });
    await act(() => { renderer = create(<ResourcesPage />); });
    expect(renderer.root.findAllByType(ResourceDial)).toHaveLength(0);
  });

  it("page switches the dial with the setup header and shows each camera's configuration", async () => {
    await act(() => { renderer = create(<ResourcesPage />); });
    expect(text(renderer.root)).toContain("Enterance_sub ✓");
    await act(async () => { await button("מד משאבים לפי מצלמה").props.onClick(); });
    expect(api).toHaveBeenCalledWith("ui/preferences", { method: "POST",
      headers: { "Content-Type": "application/json", "X-FaceID-Setup": "1" }, body: JSON.stringify({ resource_dial: false }) });
  });

  it("starts the native detector test only on cameras with a restream", async () => {
    await act(() => { renderer = create(<ResourcesPage />); });
    const options = renderer.root.findAllByType("option").map(text).filter(value => !value.includes("fps"));
    expect(options).toEqual(["Balcony", "Enterance"]);
    await act(async () => { await button("התחל בדיקה").props.onClick(); });
    expect(api).toHaveBeenCalledWith("resources/native-test", expect.objectContaining({
      body: JSON.stringify({ camera: "Balcony", fps: 4, minutes: 30 }) }));
  });
});

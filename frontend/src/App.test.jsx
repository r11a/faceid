import React from "react";
import { act, create } from "react-test-renderer";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App.jsx";

const controls = vi.hoisted(() => ({ role: "admin", enforced: false, tabs: [], crashHealth: false, walk: null, setupState: "migrated", edition: undefined }));
vi.mock("./api.js", () => ({ api: vi.fn() }));
vi.mock("./hooks.js", () => ({ useResource: path => ({
  loading: false, error: null,
  data: path === "setup/walk-test" ? controls.walk : path === "health" ? { status: "ok", queue: 7, setup: { state: controls.setupState } } : { name: "Operator", role: controls.role, enforced: controls.enforced, tabs: controls.tabs, ...(controls.edition ? { edition: controls.edition } : {}) },
}) }));
vi.mock("./AlertCenter.jsx", () => ({ AlertCenter: "mock-alert-center" }));
vi.mock("./ui.jsx", () => ({ ToastProvider: ({ children }) => children, Badge: ({ children }) => children }));
vi.mock("./pages/Daily.jsx", () => ({ EventsPage: "mock-events", PeoplePage: "mock-people", ReviewPage: "mock-review" }));
vi.mock("./pages/LiveGallery.jsx", () => ({ LiveGallery: "mock-gallery" }));
vi.mock("./pages/Monitor.jsx", () => ({ MonitorPage: "mock-monitor" }));
vi.mock("./pages/Home.jsx", () => ({ DashboardPage: "mock-home" }));
vi.mock("./pages/Faces.jsx", () => ({ FacesPage: "mock-faces" }));
vi.mock("./pages/Access1.jsx", () => ({ Access1Page: "mock-access1" }));
vi.mock("./pages/Security.jsx", () => ({ CamerasPage: "mock-live", GuestsPage: "mock-guests", IntercomPage: "mock-intercom", LivenessPage: "mock-liveness" }));
vi.mock("./pages/Management.jsx", async () => {
  const { createElement } = await import("react");
  return { AutomationsPage: "mock-automations", HealthPage: () => {
    if (controls.crashHealth) throw new Error("Health page failed");
    return createElement("mock-health");
  } };
});
vi.mock("./pages/Bots.jsx", () => ({ BotsPage: "mock-bots" }));
vi.mock("./pages/Setup.jsx", () => ({ SetupPage: "mock-setup" }));
vi.mock("./pages/Resources.jsx", () => ({ ResourcesPage: "mock-resources", ResourceDial: "mock-resource-dial" }));
vi.mock("./pages/Advanced.jsx", () => ({ AdvancedPage: "mock-advanced", CalibrationPage: "mock-calibration", LearningPage: "mock-learning", SettingsPage: "mock-settings" }));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let renderer, listeners, inputFocus, previousFocus;
const text = node => typeof node === "string" ? node : (node.children || []).map(text).join("");
const nav = className => renderer.root.findByProps({ className });
const namedButton = (parent, name) => parent.findAllByType("button").find(node => text(node).startsWith(name));
const click = async node => { expect(node).toBeDefined(); await act(() => node.props.onClick()); };
const dispatch = async (type, event = {}) => {
  await act(() => { for (const listener of listeners.get(type) || []) listener(event); });
};
const mount = async () => {
  await act(() => { renderer = create(<App />, { createNodeMock: node => node.type === "input" ? { focus: inputFocus } : null }); });
};
const expectPage = id => expect(renderer.root.findAllByType(`mock-${id}`)).toHaveLength(1);

beforeEach(() => {
  controls.walk = null; controls.role = "admin"; controls.enforced = false; controls.tabs = []; controls.crashHealth = false; controls.setupState = "migrated"; controls.edition = undefined;
  listeners = new Map(); inputFocus = vi.fn(); previousFocus = vi.fn();
  const location = { hash: "#/home", reload: vi.fn() };
  vi.stubGlobal("location", location);
  vi.stubGlobal("window", { location,
    addEventListener: vi.fn((type, listener) => {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(listener);
    }),
    removeEventListener: vi.fn((type, listener) => listeners.get(type)?.delete(listener)),
  });
  vi.stubGlobal("document", { documentElement: { dataset: {} }, activeElement: { focus: previousFocus }, getElementById: vi.fn() });
  vi.stubGlobal("localStorage", { getItem: vi.fn(() => null), setItem: vi.fn() });
});
afterEach(async () => {
  if (renderer) await act(() => renderer.unmount());
  renderer = null;
  vi.restoreAllMocks(); vi.unstubAllGlobals();
});

describe("workspace navigation", () => {
  const settings = () => click(renderer.root.findByProps({ "aria-label": "הגדרות מערכת" }));
  it("limits an enforced viewer's navigation and blocks a protected deep link before mounting it", async () => {
    Object.assign(controls, { role: 'viewer', enforced: true, tabs: ['dashboard', 'activity'] });
    await mount(); expectPage('home');
    expect(nav('workspace-primary-nav').findAllByType('button').map(text)).toEqual(['זיהויים', 'בית', 'פעילות']);
    expect(renderer.root.findAllByType('mock-alert-center')).toHaveLength(0);
    location.hash = '#/bots'; await dispatch('hashchange');
    expect(renderer.root.findAllByType('mock-bots')).toHaveLength(0);
    expect(text(renderer.root)).toContain('אין הרשאה למסך הזה');
    await click(renderer.root.findByProps({ className: 'workspace-search-toggle' }));
    expect(text(nav('workspace-search-results'))).not.toContain('רישום דרך הודעות');
  });
  it("hides the messaging bots (and their roles) in the Standalone edition", async () => {
    controls.edition = "standalone";
    location.hash = '#/bots'; await mount();
    expect(renderer.root.findAllByType('mock-bots')).toHaveLength(0);
    await click(renderer.root.findByProps({ "aria-label": "הגדרות מערכת" }));
    expect(text(nav("workspace-directory"))).not.toContain('רישום דרך הודעות');
  });
  it("does not mount data screens for an enforced unassigned account", async () => {
    Object.assign(controls, { role: 'unassigned', enforced: true, tabs: [] });
    await mount();
    expect(renderer.root.findAllByType('mock-home')).toHaveLength(0);
    expect(nav('workspace-primary-nav').findAllByType('button')).toHaveLength(0);
    expect(text(renderer.root)).toContain('אין הרשאה למסך הזה');
  });
  it("passes an operator's permissions into alert details", async () => {
    Object.assign(controls, { role: 'operator', enforced: true, tabs: ['dashboard', 'activity', 'users'] });
    await mount();
    expect(renderer.root.findByType('mock-alert-center').props.session.data.role).toBe('operator');
  });
  it("defaults to recognition and never mounts diagnostics for a viewer", async () => {
    location.hash = "";
    await mount(); expectPage("gallery");
    await click(namedButton(nav("workspace-primary-nav"), "בדיקות")); expectPage("monitor");
    controls.role = "viewer"; controls.enforced = true; controls.tabs = ["activity"];
    location.hash = "#/monitor?camera=A"; await dispatch("hashchange");
    expect(renderer.root.findAllByType("mock-monitor")).toHaveLength(0);
  });
  it("switches between the SMART destinations and the three activity views", async () => {
    await mount();
    expect(nav("smart-rail").type).toBe("aside");
    const primary = nav("workspace-primary-nav");
    expect(primary.findAllByType("button").map(text)).toEqual(["זיהויים", "בית", "פעילות", "אנשים", "מצלמות", "בדיקות", "כיול"]);
    await click(namedButton(primary, "פעילות")); expectPage("events");
    for (const [label, id] of [["לבדיקה", "review"], ["חיפוש פנים", "faces"], ["אירועים", "events"]]) {
      await click(namedButton(nav("workspace-subnav"), label)); expectPage(id);
      expect(namedButton(primary, "פעילות").props["aria-current"]).toBe("page");
    }
    await click(namedButton(primary, "אנשים")); expectPage("people");
    await click(namedButton(primary, "מצלמות")); expectPage("live");
    await click(namedButton(primary, "בית")); expectPage("home");
    expect(renderer.root.findAllByType("mock-resource-dial")).toHaveLength(0);
  });

  it("keeps settings and service tools reachable without a secondary menu on home", async () => {
    await mount();
    expect(renderer.root.findAllByProps({ className: "workspace-subnav" })).toHaveLength(0);
    const destinations = [
      ["הגדרה ראשונית", "setup"], ["הגדרות", "settings"], ["אורחים", "guests"],
      ["אוטומציות", "automations"], ["רישום דרך הודעות", "bots"], ["בקרת כניסה", "access1"],
      ["תקינות המערכת", "health"], ["משאבים ואבחון", "resources"], ["הגנה מזיוף", "liveness"],
      ["למידה מבוקרת", "learning"], ["כיול דיוק", "calibration"], ["כלים מתקדמים", "advanced"],
    ];
    for (const [label, id] of destinations) {
      await settings(); await click(namedButton(nav("workspace-directory"), label)); expectPage(id);
    }
  });

  it.each([["#faces?person=alice", "faces"], ["#/faces?unknown_id=u1", "faces"], ["#/events/old-event", "events"], ["#/access1", "access1"], ["#/intercom", "live"], ["#/intercom?camera=Gate", "setup"]])("preserves legacy deep link %s", async (hash, page) => {
    location.hash = hash; await mount(); expectPage(page); expect(location.hash).toBe(hash);
  });

  it("handles browser navigation and preserves the camera on a contextual setup link", async () => {
    await mount();
    await act(() => renderer.root.findByType("mock-home").props.navigate("setup?camera=Main%20Door"));
    expectPage("setup"); expect(location.hash).toBe("/setup?camera=Main%20Door");
    location.hash = "#/calibration?camera=front"; await dispatch("hashchange"); expectPage("calibration");
    location.hash = "#/missing"; await dispatch("hashchange"); expectPage("home");
  });

  it("resumes an active camera test from a daily screen and omits it for a viewer", async () => {
    controls.walk = { active: true, camera: "Main Gate" };
    await mount();
    await click(namedButton(renderer.root.findByProps({ className: "walk-test-notice" }), "חזרה לבדיקה"));
    expectPage("setup"); expect(location.hash).toBe("/setup?camera=Main%20Gate");
    expect(renderer.root.findAllByProps({ className: "walk-test-notice" })).toHaveLength(0);
    controls.role = "viewer"; location.hash = "#/home"; await dispatch("hashchange"); expectPage("home");
    expect(renderer.root.findAllByProps({ className: "walk-test-notice" })).toHaveLength(0);
  });

  it("recovers from a page failure by navigating to another screen", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    controls.crashHealth = true; location.hash = "#/health"; await mount();
    expect(renderer.root.findAllByProps({ className: "page-crash" })).toHaveLength(1);
    await click(namedButton(nav("workspace-primary-nav"), "בית")); expectPage("home");
    expect(renderer.root.findAllByProps({ className: "page-crash" })).toHaveLength(0);
  });
});

describe("screen search and theme", () => {
  it("contains Escape so an underlying editor keeps its unsaved changes", async () => {
    await mount(); await click(renderer.root.findByProps({ className: "workspace-search-toggle" }));
    const event = { key: "Escape", preventDefault: vi.fn(), stopPropagation: vi.fn() };
    await act(() => renderer.root.findByProps({ role: "dialog" }).props.onKeyDown(event));
    expect(event.stopPropagation).toHaveBeenCalledOnce();
    expect(renderer.root.findAllByProps({ role: "dialog" })).toHaveLength(0);
  });
  it("opens with Ctrl/Cmd K, focuses search, restores focus on Escape, and removes listeners", async () => {
    await mount(); const preventDefault = vi.fn();
    await dispatch("keydown", { key: "k", ctrlKey: true, preventDefault });
    expect(renderer.root.findAllByProps({ role: "dialog" })).toHaveLength(1);
    expect(inputFocus).toHaveBeenCalled(); expect(preventDefault).toHaveBeenCalled();
    await dispatch("keydown", { key: "Escape" });
    expect(renderer.root.findAllByProps({ role: "dialog" })).toHaveLength(0); expect(previousFocus).toHaveBeenCalled();
    await dispatch("keydown", { key: "K", metaKey: true, preventDefault });
    expect(renderer.root.findAllByProps({ role: "dialog" })).toHaveLength(1);
    await dispatch("keydown", { key: "k", metaKey: true, preventDefault });
    expect(renderer.root.findAllByProps({ role: "dialog" })).toHaveLength(0);
    await act(() => renderer.unmount()); renderer = null;
    expect([...listeners.values()].every(value => value.size === 0)).toBe(true);
  });

  it("searches every screen including experts and opens a matching result with Enter", async () => {
    await mount(); await click(renderer.root.findByProps({ className: "workspace-search-toggle" }));
    expect(nav("workspace-search-results").findAllByType("button")).toHaveLength(21);
    const input = renderer.root.findByType("input");
    await act(() => input.props.onChange({ target: { value: "Access1" } }));
    expect(nav("workspace-search-results").findAllByType("button")).toHaveLength(1);
    await act(() => input.props.onKeyDown({ key: "Enter", preventDefault: vi.fn() })); expectPage("access1");
    expect(renderer.root.findAllByProps({ role: "dialog" })).toHaveLength(0);
  });

  it("ranks an event screen title before a home subtitle match when pressing Enter", async () => {
    await mount(); await click(renderer.root.findByProps({ className: "workspace-search-toggle" }));
    const input = renderer.root.findByType("input");
    await act(() => input.props.onChange({ target: { value: "אירועים" } }));
    expect(text(nav("workspace-search-results").findAllByType("button")[0])).toContain("אירועים ותחקור");
    await act(() => input.props.onKeyDown({ key: "Enter", preventDefault: vi.fn() }));
    expectPage("events"); expect(location.hash).toBe("/events");
  });

  it("loads the saved theme and persists an explicit theme change", async () => {
    localStorage.getItem.mockReturnValue("light"); await mount();
    expect(document.documentElement.dataset.theme).toBe("light");
    await click(renderer.root.findByProps({ "aria-label": "מעבר למצב כהה" }));
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(localStorage.setItem).toHaveBeenLastCalledWith("faceid-theme", "dark");
  });

  it("keeps navigation and theme changes usable when local storage is blocked", async () => {
    localStorage.getItem.mockImplementation(() => { throw new Error("Storage denied"); });
    localStorage.setItem.mockImplementation(() => { throw new Error("Storage denied"); });
    await mount(); expectPage("home"); expect(document.documentElement.dataset.theme).toBe("dark");
    await click(renderer.root.findByProps({ "aria-label": "מעבר למצב בהיר" }));
    expect(document.documentElement.dataset.theme).toBe("light");
    await click(namedButton(nav("workspace-primary-nav"), "אנשים")); expectPage("people");
  });
});

describe("setup wizard entry", () => {
  it("opens the wizard on a blank installation", async () => {
    controls.setupState = "fresh";
    await mount();
    expectPage("setup");
    expect(location.hash).toBe("/setup");
  });

  it("keeps the dashboard after an upgrade and offers setup under management", async () => {
    await mount();
    expectPage("home");
    location.hash = "#/management";
    await dispatch("hashchange");
    expect(text(renderer.root)).toContain("הגדרה ראשונית");
  });
});

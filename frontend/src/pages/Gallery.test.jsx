import React from "react";
import { act, create } from "react-test-renderer";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AdvancedPage, LearningPage } from "./Advanced.jsx";

const { api, resources } = vi.hoisted(() => ({ api: vi.fn(), resources: {} }));
vi.mock("../api.js", () => ({ api, assetUrl: path => `/${path}` }));
vi.mock("../hooks.js", () => ({ useResource: path => ({ loading: false, error: null, reload: vi.fn(), ...resources[path] }) }));
vi.mock("../ui.jsx", async original => ({ ...(await original()), useToast: () => vi.fn() }));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let renderer;
const text = node => typeof node === "string" ? node : (node.children || []).map(text).join("");
const button = label => renderer.root.findAllByType("button").find(node => text(node).includes(label));
const show = async page => { await act(() => { renderer = create(page); }); };

beforeEach(() => { api.mockReset(); for (const key of Object.keys(resources)) delete resources[key]; });
afterEach(async () => { if (renderer) await act(() => renderer.unmount()); renderer = null; });

describe("photos per door camera", () => {
  const person = extra => ({ slug: "dana", person: "Dana", images: [{}, {}, {}, {}], advice: ["הכיסוי נראה מאוזן"], review_count: 0, ...extra });
  const open = async extra => { resources["gallery-coach"] = { data: { people: [person(extra)] } }; resources.backfill = { data: {} }; await show(<LearningPage />); };

  it("names the door cameras that have fewer than three photos", async () => {
    await open({ door_coverage: [{ camera: "Entrance", photos: 3, enough: true }, { camera: "Gate", photos: 1, enough: false }], other_photos: 2 });
    const page = text(renderer.root);
    for (const part of ["Entrance · 3", "Gate · 1", "אחרות והעלאות · 2", "חסרות מ־Gate.", "חסרות תמונות ממצלמת דלת"]) expect(page).toContain(part);
    for (const part of ["כיסוי תקין", "הכיסוי נראה מאוזן"]) expect(page).not.toContain(part);
  });
  it("is quiet when nothing is missing or no camera opens a door", async () => {
    await open({ door_coverage: [{ camera: "Entrance", photos: 4, enough: true }], other_photos: 0 });
    expect(text(renderer.root)).not.toContain("חסרות");
    expect(text(renderer.root)).toContain("כיסוי תקין");
    await act(() => renderer.unmount());
    await open({ door_coverage: [], other_photos: 4 });
    expect(text(renderer.root)).not.toContain("מצלמת דלת");
  });
  it("keeps the other suggestions after one is approved", async () => {
    await open({ door_coverage: [], other_photos: 4 });
    api.mockResolvedValueOnce({ angles: { center: 4, left: 0, right: 0 }, missing: [], unmeasured: 0, partial: false, suggestions: [
      { token: "a", camera: "Gate", angle: "left", preview: "x", score: .8 }, { token: "b", camera: "Gate", angle: "right", preview: "x", score: .8 }] });
    await act(async () => { await button("בדיקת זוויות").props.onClick(); });
    api.mockResolvedValueOnce({ added: 1 });
    await act(async () => { await button("אישור והוספה לגלריה").props.onClick(); });
    expect(JSON.parse(api.mock.calls[1][1].body)).toEqual({ token: "a", person: "dana" });
    expect(renderer.root.findAllByType("img")).toHaveLength(1);
    expect(text(renderer.root)).toContain("פנייה לימין התמונה");
  });
});

describe("gallery clean-up", () => {
  it("starts at 0.90 and asks for a new preview when the slider moves", async () => {
    resources.persons = { data: {} };
    resources.body = { data: {} }; resources.users = { data: {} };
    await show(<AdvancedPage />);
    await act(() => { button("תחזוקת גלריה").props.onClick(); });
    api.mockResolvedValueOnce({ would_remove: 2, same_image: 1, similar_face: 1 });
    expect(button("העבר כפילויות הצידה").props.disabled).toBe(true);
    await act(async () => { await button("בדיקת תחזית").props.onClick(); });
    expect(JSON.parse(api.mock.calls[0][1].body)).toEqual({ threshold: .9, dry_run: true });
    expect(button("העבר כפילויות הצידה").props.disabled).toBe(false);
    await act(() => { renderer.root.findAllByType("input").find(node => node.props.type === "range").props.onChange({ target: { value: "0.7" } }); });
    expect(button("העבר כפילויות הצידה").props.disabled).toBe(true);
  });
});

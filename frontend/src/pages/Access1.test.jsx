import React from "react";
import { act, create } from "react-test-renderer";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Access1Page } from "./Access1.jsx";

const { api, resource } = vi.hoisted(() => ({ api: vi.fn(), resource: {} }));
vi.mock("../api.js", () => ({ api }));
vi.mock("../hooks.js", () => ({ useResource: () => resource }));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let renderer;
const text = node => typeof node === "string" ? node : (node.children || []).map(text).join("");
const button = name => renderer.root.findAllByType("button").find(node => text(node) === name);
const click = async name => { await act(async () => { await button(name).props.onClick(); }); };
const enterCode = async code => {
  await act(() => renderer.root.findByType("textarea").props.onChange({ target: { value: code } }));
};
const mount = async () => {
  await act(() => { renderer = create(<Access1Page />); });
  await click("English");
};

beforeEach(() => {
  vi.useFakeTimers();
  api.mockReset();
  Object.assign(resource, {
    loading: false, error: null, reload: vi.fn(),
    data: { enabled: false, state: "disabled", instance_id: "test-installation", attempts: [] },
  });
});
afterEach(async () => {
  if (renderer) await act(() => renderer.unmount());
  renderer = null;
  vi.useRealTimers();
});

describe("Access1 pairing wizard", () => {
  it("checks an existing connection without restarting the pairing wizard",async()=>{
    resource.data.enabled=true;
    resource.setData=vi.fn();api.mockResolvedValue({state:'connected',requests_enabled:false});
    await mount();await click('Check connection');
    expect(api.mock.calls.map(([path])=>path)).toEqual(['access1/connection']);
    expect(resource.setData).toHaveBeenCalledWith({state:'connected',requests_enabled:false});
  });

  it("lists the cameras that opened doors before the update until somebody decides", async () => {
    await mount();
    expect(JSON.stringify(renderer.toJSON())).not.toContain("opened doors before");
    resource.data.door_before = ["front"];
    await mount();
    expect(JSON.stringify(renderer.toJSON())).toContain("opened doors before");
    await click("Not a door camera");
    expect(api).toHaveBeenCalledWith("access1/door-camera", { method: "POST", headers: { "X-Access1-Pairing": "1" },
      body: JSON.stringify({ camera: "front", enabled: false }) });
  });

  it("says why door requests wait", async () => {
    resource.data.enabled = true;
    for (const [wait, words] of [[null, ""], ["door_list_unconfirmed", "has confirmed its door cameras"],
                                 ["access1_credentials_invalid", "paired again"], ["access1_update_required", "Update Access1"],
                                 ["access1_answer_invalid", "invalid answer"], ["access1_requests_disabled", "switched off in Access1"],
                                 ["door_pool_outdated", "older backup"], ["restart_required", "Restart FaceID"]]) {
      resource.data.door_sync = { requests_wait: wait };
      await mount();
      const shown = renderer.root.findAllByProps({ role: "alert" }).map(text).join("");
      expect(words ? shown.includes(words) : !shown.includes("Door requests")).toBe(true);
    }
  });

  it("keeps setup gated while the administrator check is pending and after denial", async () => {
    let rejectAdmin;
    api.mockImplementation(() => new Promise((_, reject) => { rejectAdmin = reject; }));
    await mount();
    await act(() => { button("Connect to Access1").props.onClick(); });
    expect(api.mock.calls.map(([path]) => path)).toEqual(["access1/pairing/admin"]);
    expect(renderer.root.findAllByType("textarea")).toHaveLength(0);
    expect(button("Connect to Access1").props.disabled).toBe(true);
    await act(async () => { rejectAdmin(Object.assign(new Error("PRIVATE_ADMIN_DETAIL"), { status: 403 })); });
    expect(renderer.root.findAllByType("textarea")).toHaveLength(0);
    expect(text(renderer.root.findByProps({ role: "alert" }))).toContain("Open from the HA sidebar as administrator.");
    expect(JSON.stringify(renderer.toJSON())).not.toContain("PRIVATE_ADMIN_DETAIL");
    expect(api).toHaveBeenCalledTimes(1);
  });

  it("submits only the trimmed code with the pairing header and clears it before review or expiry", async () => {
    api.mockImplementation(async path => path === "access1" ? { state: "pairing_expired" } : { state: "review" });
    await mount();
    await click("Connect to Access1");
    expect(button("Submit").props.disabled).toBe(true);
    await enterCode("  sensitive-single-use-code  ");
    await click("Submit");
    const submission = api.mock.calls.find(([path]) => path === "access1/pairing/submit");
    expect(submission[1]).toEqual({
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Access1-Pairing": "1" },
      body: JSON.stringify({ code: "sensitive-single-use-code" }),
    });
    expect(renderer.root.findAllByType("textarea")).toHaveLength(0);
    expect(JSON.stringify(renderer.toJSON())).not.toContain("sensitive-single-use-code");
    expect(text(renderer.root.findByProps({ role: "status" }))).toContain("Return to Access1 and press Approve connection.");
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(renderer.root.findByType("textarea").props.value).toBe("");
    expect(button("Submit").props.disabled).toBe(true);
    expect(text(renderer.root.findByProps({ role: "alert" }))).toContain("Code expired.");
  });

  it("waits for Access1 approval before showing connected and stops polling afterwards", async () => {
    let approved = false;
    api.mockImplementation(async path => path === "access1" ? { state: approved ? "ready" : "pairing_pending" } : { state: "review" });
    await mount();
    await click("Connect to Access1");
    await enterCode("fixture-code");
    await click("Submit");
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(text(renderer.root.findByProps({ role: "status" }))).toContain("Return to Access1");
    expect(resource.reload).not.toHaveBeenCalled();
    approved = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(text(renderer.root.findByProps({ role: "status" }))).toContain("Then in Access1: cameras in Doors, faces in user cards.");
    expect(resource.reload).toHaveBeenCalledTimes(1);
    const count = api.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(9000); });
    expect(api).toHaveBeenCalledTimes(count);
  });

  it.each([
    ["PRIVATE_UPSTREAM_TOKEN arbitrary response body", "Connection not completed."],
    ["Access1 pairing: stage=tls reason=certificate_verification_failed PRIVATE_UPSTREAM_TOKEN", "Connection not completed."],
    ["Access1 pairing: stage=tls reason=certificate_verification_failed", "Access1 certificate verification failed. [tls / certificate_verification_failed]"],
  ])("sanitizes a setup failure: %s", async (message, expected) => {
    api.mockImplementation(async path => {
      if (path === "access1/pairing/submit") throw new Error(message);
      return { administrator: true };
    });
    await mount();
    await click("Connect to Access1");
    await enterCode("client-fixture-code");
    await click("Submit");
    expect(text(renderer.root.findByProps({ role: "alert" }))).toContain(expected);
    expect(JSON.stringify(renderer.toJSON())).not.toContain("PRIVATE_UPSTREAM_TOKEN");
  });
});

describe("Secure connector setting",()=>{
  afterEach(()=>vi.unstubAllGlobals());
  it("defaults on, shows risk and cancels without saving",async()=>{
    const confirm=vi.fn(()=>false);vi.stubGlobal('window',{confirm});
    await mount();
    const toggle=renderer.root.findByProps({role:'switch'});
    expect(toggle.props['aria-checked']).toBe(true);
    await act(async()=>{await toggle.props.onClick();});
    expect(confirm).toHaveBeenCalledOnce();
    expect(confirm.mock.calls[0][0]).toContain('unauthorized access request');
    expect(api).not.toHaveBeenCalled();
  });
  it("saves explicit risk approval and leaves off after success",async()=>{
    vi.stubGlobal('window',{confirm:vi.fn(()=>true)});
    api.mockResolvedValue({secure:false});await mount();
    await act(async()=>{await renderer.root.findByProps({role:'switch'}).props.onClick();});
    expect(api.mock.calls[0][0]).toBe('access1/security');
    expect(JSON.parse(api.mock.calls[0][1].body)).toEqual({secure:false,risk_acknowledged:true});
    expect(renderer.root.findByProps({role:'switch'}).props['aria-checked']).toBe(false);
    expect(text(renderer.root.findByProps({role:'note'}))).toContain('Secure is OFF');
  });
  it("keeps on after denial and enables secure without a risk dialog",async()=>{
    vi.stubGlobal('window',{confirm:vi.fn(()=>true)});
    api.mockRejectedValue({status:403});await mount();
    await act(async()=>{await renderer.root.findByProps({role:'switch'}).props.onClick();});
    expect(renderer.root.findByProps({role:'switch'}).props['aria-checked']).toBe(true);
    expect(text(renderer.root.findByProps({role:'alert'}))).toContain('administrator');
    await act(()=>renderer.unmount());renderer=null;
    resource.data.secure=false;api.mockResolvedValue({secure:true});window.confirm.mockClear();
    await mount();
    await act(async()=>{await renderer.root.findByProps({role:'switch'}).props.onClick();});
    expect(window.confirm).not.toHaveBeenCalled();
    expect(renderer.root.findByProps({role:'switch'}).props['aria-checked']).toBe(true);
  });

  it("keeps secure on after a failed save without exposing private backend details",async()=>{
    vi.stubGlobal('window',{confirm:vi.fn(()=>true)});
    api.mockRejectedValue(Object.assign(new Error('PRIVATE_UPSTREAM_TOKEN'),{status:500}));
    await mount();
    await act(async()=>{await renderer.root.findByProps({role:'switch'}).props.onClick();});
    expect(renderer.root.findByProps({role:'switch'}).props['aria-checked']).toBe(true);
    expect(text(renderer.root.findByProps({role:'alert'}))).toContain('not saved');
    expect(JSON.stringify(renderer.toJSON())).not.toContain('PRIVATE_UPSTREAM_TOKEN');
    expect(resource.reload).not.toHaveBeenCalled();
  });
});

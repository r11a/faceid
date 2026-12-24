import React from "react";
import { act, create } from "react-test-renderer";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HealthPage, AutomationsPage } from "./pages/Management.jsx";
import { CalibrationPage, LearningPage } from "./pages/Advanced.jsx";
import { FaceExplorer } from "./pages/Faces.jsx";
import { EventModal, EventsPage } from "./pages/Daily.jsx";
import { ActionGroup, ActionsMenu, ToastProvider, useToast } from "./ui.jsx";
import { useImageRetry, useResource } from "./hooks.js";
import { api } from "./api.js";

vi.mock("./hooks.js", async importOriginal => ({ ...await importOriginal(), useResource: vi.fn() }));
vi.mock("./api.js", () => ({ api: vi.fn(), assetUrl: path => `/ingress/${path}`,
  query: params => params?.event_id ? new URLSearchParams(params).toString() : "" }));
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let renderer;
beforeEach(() => {
  vi.stubGlobal("window", { addEventListener: vi.fn(), removeEventListener: vi.fn(), setTimeout: vi.fn() });
  api.mockReset();
});
afterEach(async () => { if (renderer) await act(() => renderer.unmount()); renderer = null; vi.useRealTimers(); vi.unstubAllGlobals(); });
function resources(values) {
  useResource.mockImplementation(path => ({ data: values[path] || {}, loading: false, reload: vi.fn() }));
}

describe("actual health contract", () => {
  it("separates camera wait, coverage and automatic GPU activity with no fabricated matches", () => {
    const duration = {samples: 6, p50_ms: 430, p95_ms: 560};
    resources({health: { engine: {scheduler: {overlap: {enabled:true,pairs:7}}},
      performance: { native_frames: {
        Axis: { wait: duration, grades:{distant:8,ready:2} },
        Face: { wait: {samples:1,p50_ms:0,p95_ms:99}, grades:{} }
      }, native_detection_to_recognition: {Axis:duration},
      native_first_quality_to_recognition: {Axis:{samples:1,p95_ms:263}}
    }}, "system-report": {}});
    const html = renderToStaticMarkup(<HealthPage />);
    for (const v of ["תזמון GPU אוטומטי", "רוב הפנים רחוקות", "המתנה למנוע בעומס",
      "ממתין לזיהוי ראשון", "263 ms", "1 מתוך 6", "חישובים חופפים בין מצלמות מאז ההפעלה · 7"]) expect(html).toContain(v);
    expect(html).not.toContain("NaN");
  });
  it("names damaged people and offers the way out of damaged camera settings", async () => {
    resources({ health: {}, "system-report": {} });
    expect(renderToStaticMarkup(<HealthPage />)).not.toContain("פגו");
    resources({ health: { damaged_people: ["noa"], camera_settings_damaged: true }, "system-report": {} });
    vi.stubGlobal("confirm", vi.fn(() => false));
    await act(() => { renderer = create(<ToastProvider><HealthPage /></ToastProvider>); });
    expect(JSON.stringify(renderer.toJSON())).toContain("noa");
    const button = renderer.root.findAllByType("button").find(node => node.children.includes("התחלה מחדש של הגדרות המצלמות"));
    await act(async () => { await button.props.onClick(); });
    expect(api).not.toHaveBeenCalled();
    confirm.mockReturnValue(true);
    await act(async () => { await button.props.onClick(); });
    expect(api.mock.calls[0][0]).toBe("cameras/settings/start-over");
  });
  it("separates native camera timing and actual precision from MQTT timing", () => {
    resources({ health: { engine: {native_precision:"f16"}, performance: {native_live_to_recognition: { Axis: {samples:3,p50_ms:725,p95_ms:1290} }} }, "system-report": {} });
    const html = renderToStaticMarkup(<HealthPage />);
    for (const value of ["Axis", "725 ms", "1290 ms", "FP16"]) expect(html).toContain(value);
  });
  it("distinguishes local approach time and partial or missing quality coverage", () => {
    const row = { samples: 5, p50_ms: 1800, p95_ms: 2110 };
    const cameras = { Axis: row, Face: row };
    resources({health:{performance:{native_live_to_recognition:cameras,
      native_detection_to_recognition:cameras, native_quality_to_recognition:{
        Axis: { samples: 4, p50_ms: 441, p95_ms: 527 }
      }}}, "system-report":{}});
    const html = renderToStaticMarkup(<HealthPage />);
    for (const value of ["Axis · מגילוי ראשון", "1800 ms", "441 ms", "527 ms", "4 מתוך 5", "0 מתוך 5", "—"]) expect(html).toContain(value);
  });
  it("shows full approach time and identifies the subset with restarted evidence", () => {
    const row = { samples: 5, p50_ms: 4145, p95_ms: 4728 };
    resources({health:{performance:{native_live_to_recognition:{Axis:row},
      native_detection_to_recognition:{Axis:row},
      native_continuous_to_recognition:{Axis:{samples:5, p50_ms:636, p95_ms:1031}},
      native_rebound_to_recognition:{
        Axis: { samples: 2, p50_ms: 862, p95_ms: 928 }
      }}}, "system-report":{}});
    const html = renderToStaticMarkup(<HealthPage />);
    for (const value of ["4145 ms", "862 ms", "2 מתוך 5", "חידוש המעקב", "636 ms", "1031 ms", "הרצף האחרון"]) expect(html).toContain(value);
  });
  it("keeps candidate-to-confirmation separate from the 64 px quality clock", () => {
    const row = { samples: 5, p50_ms: 1500, p95_ms: 2110 };
    resources({health:{performance:{native_live_to_recognition:{Axis:row},
      native_detection_to_recognition:{Axis:row}, native_candidate_to_recognition:{
        Axis: { samples: 5, p50_ms: 387, p95_ms: 620 }
      }}}, "system-report":{}});
    const html = renderToStaticMarkup(<HealthPage />);
    for (const value of ["387 ms", "620 ms", "0 מתוך 5"]) expect(html).toContain(value);
  });
  it("keeps camera recommendations read-only until a specific photo is approved", async () => {
    resources({"gallery-coach":{people:[{slug:"alice", person:"Alice", images:[]}]},backfill:{}});
    api.mockResolvedValueOnce({angles:{center:1,left:0,right:0},missing:["left","right"],unmeasured:0,
      suggestions:[{token:"bound",camera:"Lobby",angle:"left",preview:"data:image/jpeg;base64,AA=="}]});
    await act(async () => {renderer=create(<ToastProvider><LearningPage /></ToastProvider>);});
    const button = text => renderer.root.findAllByType("button").find(b=>b.children.join("").includes(text));
    expect(api).not.toHaveBeenCalled();
    expect(button("בדיקת זוויות")).toBeDefined();
    await act(async()=>button("בדיקת זוויות").props.onClick());
    expect(api).toHaveBeenCalledTimes(1);
    expect(JSON.stringify(renderer.toJSON())).toContain("Lobby");
    api.mockResolvedValueOnce({added:1});
    await act(async()=>button("אישור והוספה").props.onClick());
    expect(api).toHaveBeenLastCalledWith("faces/enroll", {method:"POST",body:JSON.stringify({token:"bound",person:"alice"})});
  });
  it("shows local GPU wait separately from model compute", () => {
    resources({health:{performance:{native_model_wait:{samples:6,p50_ms:17,p95_ms:51},
      native_model_compute:{samples:6,p50_ms:144,p95_ms:207}}}, "system-report":{}});
    const html = renderToStaticMarkup(<HealthPage />);
    for (const value of ["המתנה למנוע", "17 ms", "51 ms", "144 ms", "207 ms"]) expect(html).toContain(value);
  });
  const operator = {data:{role:'operator',enforced:true,tabs:['health-center','automations','calibration','users']}};
  it('gives operators a useful basic status without requesting the private system report', () => {
    resources({health:{status:'ok',version:'7.0.0',queue:2}});
    const html=renderToStaticMarkup(<HealthPage session={operator} />);
    expect(useResource).toHaveBeenCalledWith('system-report',expect.objectContaining({enabled:false}));
    expect(html).toContain('7.0.0');
    expect(html).not.toContain('יש רכיבים שדורשים בדיקה');
  });
  it('does not claim that hidden MQTT status is disconnected', () => {
    resources({health:{status:'ok'},users:{users:[]}});
    const html=renderToStaticMarkup(<AutomationsPage session={operator} />);
    expect(html).not.toContain('MQTT אינו מחובר');
    expect(html).toContain('מצב החיבור אינו זמין');
  });
  it('keeps calibration recommendations readable without offering operators an admin write', () => {
    resources({calibration:{ready:true,security_ready:true,recommended:{threshold:.52,margin:.08}}});
    const html=renderToStaticMarkup(<CalibrationPage session={operator} />);
    expect(html).toContain('המלצת המערכת');
    expect(html).not.toContain('החלת ההמלצה');
  });
  it('compares the present and proposed calibration and lets only a validated one be applied', () => {
    const numbers={events:20,known_events:10,unknown_events:10,tar:.9,frr:.1,far:0,false_accepts:0,false_identifications:1,false_identification_rate:.1};
    const page=report=>renderToStaticMarkup((resources({calibration:report}),<CalibrationPage />));
    const current={threshold:.5,margin:.08,...numbers},recommended={threshold:.6,margin:.1,...numbers,false_identifications:0,false_identification_rate:0};
    const early=page({ready:true,security_ready:false,current,recommended});
    expect(early).toContain('פעיל כעת · סף זיהוי 0.50 · פער 0.08');
    expect(early).toContain('השוואה ראשונית בלבד');
    for(const words of ['20 / 100','10 / 30','נותרו 80 אירועים','1 · 10%','0 · 0%','0.50','0.60'])expect(early).toContain(words);
    expect(early).toMatch(/disabled=""[^>]*>.*החלת ההמלצה/);
    expect(page({ready:true,security_ready:true,current,recommended})).not.toContain('disabled=""');
    const none=page({ready:true,security_ready:true,current,recommended:null});
    expect(none).toContain('להשאיר את ההגדרות הנוכחיות');
    expect(none).not.toContain('החלת ההמלצה');
    expect(page({ready:false})).toContain('—');
    expect(page({ready:true,current,unusable_events:7})).toContain('ב־7 אירועים נוספים');
    expect(none).not.toContain('אינם נספרים');
  });
  it("shows successful Frigate and MQTT reports without an invented entity count", () => {
    resources({ health: { version: "6.4.11", engine: { providers: ["CPU"] } }, "system-report": { frigate: { reachable: true, tls_verified: false }, mqtt: { connected: true } } });
    const html = renderToStaticMarkup(<HealthPage />);
    expect(html).not.toContain('class="bad"');
    expect(html).toContain("אימות TLS כבוי");
    expect(html).not.toContain("0 ישויות");
  });
  it("shows the selected hardware, CPU budget and reason for fallback", () => {
    resources({ health: { engine: { hardware: {
      requested_backend: "auto", active_backend: "openvino_cpu", cpu_budget: 8,
      effective_cpu_threads: 4, openvino_devices: ["GPU.0", "CPU"],
      fallback_reason: "openvino_gpu_runtime_failed",
    } } } });
    const html = renderToStaticMarkup(<HealthPage />);
    for (const label of ["אוטומטי", "OpenVINO CPU", "4", "8", "GPU.0", "במהלך הזיהוי", "מאיץ הזיהוי"]) {
      expect(html).toContain(label);
    }
  });
  it("warns about a device fault and an automatic restart only when there was one", () => {
    const page = (reason, at) => { resources({ health: { engine: { hardware: { active_backend: "openvino_gpu", fallback_reason: reason } },
      watchdog: { checks: { self_restart: at } } } }); return renderToStaticMarkup(<HealthPage />); };
    for (const reason of [null, "openvino_gpu_unavailable"]) expect(page(reason, null)).not.toMatch(/מאיץ הזיהוי|הפעלה מחדש אוטומטית/);
    expect(page("openvino_gpu_runtime_failed", 1766480000)).toMatch(/מאיץ הזיהוי.*הפעלה מחדש אוטומטית/);
  });
  it("reports degraded recovery even after a second device setup error", () => {
    const page = device_recovery => {
      resources({ health: { engine: { hardware: { fallback_reason: "openvino_gpu_setup_failed" } },
        watchdog: { checks: { device_recovery } } } });
      return renderToStaticMarkup(<HealthPage />);
    };
    expect(page({ degraded: true, stalled: true })).toMatch(/התאוששות המאיץ.*מאיץ הזיהוי/);
    expect(page({ overlap_lost: true })).toContain("שיתוף GPU");
    expect(page({})).not.toContain("התאוששות המאיץ");
  });
  it("does not treat webhook statistics or missing status as a broker connection", () => {
    resources({ "system-report": { frigate: { reachable: false, http_status: 403 }, mqtt: { webhooks: 0, queued: 0 } } });
    const html = renderToStaticMarkup(<HealthPage />);
    expect(html).toContain("Frigate HTTP 403");
    expect(html).toContain("מצב החיבור לא דווח");
  });
});

describe("HTTP ingress reviews", () => {
  it('keeps the operator role when event details open nested face history', async () => {
    const session={data:{role:'operator',enforced:true,tabs:['users','activity']}};
    resources({'audit/e1':{event:{event_id:'e1',status:'recognized',person:'Alice'}}});
    api.mockImplementation(path=>Promise.resolve(path.startsWith('faces/event/') ? {samples:[]} : {events:[],total:0,cameras:[]}));
    await act(()=>{renderer=create(<EventModal eventId="e1" session={session} onClose={vi.fn()} />);});
    await act(async()=>renderer.root.findAllByType('button').find(button=>button.children.includes('כל ההופעות של הפנים')).props.onClick());
    expect(renderer.root.findByType(FaceExplorer).props.session).toBe(session);
    expect(JSON.stringify(renderer.toJSON())).not.toContain('סרוק תמונות היסטוריות זמינות');
  });
  it('lets viewers read event evidence while withholding mutation controls and private requests', async () => {
    resources({ 'audit/e1': { event: { event_id: 'e1', status: 'recognized', person: 'Alice', camera: 'Door' } },
      'activity/e1/references': { references: [{ url: 'media/persons/alice/face.jpg', caption: 'private' }] } });
    const session={data:{role:'viewer',enforced:true,tabs:['dashboard','activity']}};
    await act(() => {renderer=create(<EventModal eventId="e1" people={[]} session={session} onClose={vi.fn()} />);});
    const content=JSON.stringify(renderer.toJSON());
    expect(content).toContain('Alice');expect(content).not.toContain('מי באמת הופיע');expect(content).not.toContain('בטל אימות');
    expect(content).not.toContain('לימוד גוף');expect(content).not.toContain('media/persons/');expect(content).not.toContain('בחר תמונות פנים');
    expect(useResource.mock.calls.filter(([path])=>path.startsWith('access1'))).toHaveLength(0);
    expect(useResource).toHaveBeenCalledWith('activity/e1/references', expect.objectContaining({enabled:false}));
    expect(api).not.toHaveBeenCalled();
  });
  it('does not load the private users directory on the viewer activity page', () => {
    resources({'activity?':{events:[],total:0}});
    renderToStaticMarkup(<EventsPage session={{data:{role:'viewer',enforced:true,tabs:['activity']}}} />);
    expect(useResource).toHaveBeenCalledWith('users', expect.objectContaining({enabled:false}));
  });
  it("keeps recognition independent of another event's door confirmation and this controller's acknowledgement", () => {
    const attempt = { face_event_id: "door-event", state: "accepted", result: JSON.stringify({ execution_confirmed: true, door_open_confirmed: false }) };
    const data = { "audit/door-event": { event: { status: "recognized", person: "Alice", camera: "Door" } }, "access1?event_id=door-event": { attempts: [
      { face_event_id: "other", state: "completed", result: { door_open_confirmed: true } }, attempt,
    ] } };
    resources(data);
    const render = () => renderToStaticMarkup(<EventModal eventId="door-event" people={[]} onClose={() => {}} />);
    expect(render()).toContain("Alice");
    expect(render()).toContain("הבקשה התקבלה · פתיחת הדלת לא אומתה");
    expect(render()).not.toContain("פתיחת הדלת אומתה");
    attempt.result = JSON.stringify({ door_open_confirmed: true });
    expect(render()).toContain("פתיחת הדלת אומתה");
    data["access1?event_id=door-event"].attempts = data["access1?event_id=door-event"].attempts.slice(0, 1);
    expect(render()).toContain("אין תוצאת כניסה לאירוע ברשומות האחרונות");
  });

  it("refreshes native list and modal images from the current event revision", async () => {
    const event = { event_id: "faceid-door-1", updated_ts: 100, status: "recognized" };
    const values = { "activity?": { events: [event] }, "audit/faceid-door-1": { event } };
    resources(values);
    expect(renderToStaticMarkup(<EventsPage />)).toContain("faceid-door-1/image?thumbnail=true&amp;faceid_version=100");
    const props = { eventId: event.event_id, people: [], onClose: vi.fn() };
    await act(() => { renderer = create(<EventModal {...props} />); });
    await act(() => renderer.root.findAllByType("button").find(button => button.children.includes("חזרה לתמונה")).props.onClick());
    expect(renderer.root.findByProps({ alt: "צילום האירוע" }).props.src).toBe("/ingress/api/activity/faceid-door-1/image?faceid_version=100");
    event.updated_ts = 101;
    await act(() => renderer.update(<EventModal {...props} />));
    expect(renderer.root.findByProps({ alt: "צילום האירוע" }).props.src).toBe("/ingress/api/activity/faceid-door-1/image?faceid_version=101");
  });

  it("shows the clearer picture first and the picture of the recognition on request", async () => {
    const event = { event_id: "native-door-1", updated_ts: 100, status: "recognized" };
    resources({ "audit/native-door-1": { event } });
    const props = { eventId: event.event_id, people: [], onClose: vi.fn() };
    const button = name => renderer.root.findAllByType("button").find(item => item.children.includes(name));
    const picture = () => renderer.root.findByProps({ alt: "צילום האירוע" }).props.src;
    await act(() => { renderer = create(<EventModal {...props} />); });
    await act(() => button("חזרה לתמונה").props.onClick());
    expect(button("הצג את תמונת הזיהוי")).toBeUndefined();
    Object.assign(event, { picture_ts: 90, better_picture_ts: 93 });
    await act(() => renderer.update(<EventModal {...props} />));
    expect(picture()).not.toContain("original");
    await act(() => button("הצג את תמונת הזיהוי").props.onClick());
    expect(picture()).toContain("image?original=true&faceid_version=100");
    await act(() => button("הצג תמונה ברורה").props.onClick());
    expect(picture()).not.toContain("original");
  });

  it("keeps event rows as a single button with a noninteractive thumbnail", () => {
    resources({ users: { users: [{ name: "Test", slug: "test", watchlist: "black" }] },
      "activity?": { events: [{ event_id: "row-1", status: "recognized", person: "Test", camera: "Door", start_ts: 1, score: .8 }] } });
    const html = renderToStaticMarkup(<EventsPage />);
    expect(html).toContain('class="event-row blacklist-outline"');
    expect(html).toContain('<span class="event-thumb"');
    expect(html).not.toContain('<button class="event-thumb"');
    expect(html).toContain('aria-label="מתאריך"');
    expect(html).toContain('aria-label="עד תאריך"');
  });

  it("adds an explicitly chosen event face through enrollment, not the audit-label API", async () => {
    resources({ "audit/e1": { event: { status: "unknown", event_id: "e1" } },
      "faces/event/e1/references?": { candidates: [{ token: "selected-face", usable: true }] } });
    await act(() => { renderer = create(<EventModal eventId="e1" people={[{ name: "Test", slug: "test" }]} onClose={vi.fn()} />); });
    await act(() => renderer.root.findByType("select").props.onChange({ target: { value: "Test" } }));
    const open = renderer.root.findAllByType("button").find(x => x.children.includes("בחר תמונות פנים להוספה לאדם שנבחר"));
    await act(() => open.props.onClick());
    expect(api).not.toHaveBeenCalled();
    api.mockResolvedValue({ added: true, reference_count: 1, ready: true });
    await act(async () => { await renderer.root.findAllByType("button").find(x => x.children.includes("הוסף לגלריה")).props.onClick(); });
    expect(api).toHaveBeenCalledWith("faces/enroll", { method: "POST", body: JSON.stringify({ token: "selected-face", person: "test" }) });
  });

  it("can display the original backend error without crypto.randomUUID", async () => {
    vi.stubGlobal("crypto", {});
    function Trigger() { const toast = useToast(); return <button onClick={() => toast("Wait for the event to finish", "error")}>show</button>; }
    await act(() => { renderer = create(<ToastProvider><Trigger /></ToastProvider>); });
    await act(() => renderer.root.findByType(Trigger).findByType("button").props.onClick());
    expect(JSON.stringify(renderer.toJSON())).toContain("Wait for the event to finish");
  });
  it("blocks review while processing then enables it after the event report refreshes", async () => {
    const values = { "audit/e1": { event: { status: "processing", event_id: "e1" } } };
    resources(values);
    const props = { eventId: "e1", people: [{ name: "Test", slug: "test" }], onClose: vi.fn() };
    await act(() => { renderer = create(<EventModal {...props} />); });
    let button = renderer.root.findAllByType("button").find(x => x.children.includes("זה אדם לא מוכר"));
    expect(button.props.disabled).toBe(true);
    await act(() => button.props.onClick());
    expect(api).not.toHaveBeenCalled();
    expect(useResource).toHaveBeenCalledWith("audit/e1", { poll: 3000 });
    values["audit/e1"].event.status = "unknown";
    await act(() => renderer.update(<EventModal {...props} />));
    button = renderer.root.findAllByType("button").find(x => x.children.includes("זה אדם לא מוכר"));
    expect(button.props.disabled).toBe(false);
    expect(JSON.stringify(renderer.toJSON())).toContain("אינו מוסיף תמונת פנים");
  });
});


describe("shared secondary actions", () => {
  it("keeps the primary action visible and opens the others only on demand", async () => {
    const primary = vi.fn(), secondary = vi.fn();
    await act(() => { renderer = create(<ActionGroup><><button onClick={secondary}>Search</button><button className="button primary" onClick={primary}>Add person</button></></ActionGroup>); });
    expect(renderer.root.findAllByProps({ role: "menu" })).toHaveLength(0);
    expect(renderer.root.findAllByType("button").map(node => node.children.filter(x => typeof x === "string").join(""))).toContain("Add person");
    const trigger = renderer.root.findByProps({ "aria-haspopup": "menu" });
    await act(() => trigger.props.onClick());
    expect(trigger.props["aria-expanded"]).toBe(true);
    const action = renderer.root.findByProps({ role: "menuitem" });
    await act(() => action.props.onClick());
    expect(secondary).toHaveBeenCalledOnce(); expect(primary).not.toHaveBeenCalled();
    await act(() => renderer.root.findByProps({ role: "menu" }).props.onClick({ target: { closest: () => ({}) } }));
    expect(renderer.root.findAllByProps({ role: "menu" })).toHaveLength(0);
  });
  it("closes with Escape without closing the surrounding dialog", async () => {
    await act(() => { renderer = create(<ActionsMenu><button disabled>Unavailable</button><button>Settings</button></ActionsMenu>); });
    await act(() => renderer.root.findByProps({ "aria-haspopup": "menu" }).props.onClick());
    const event = { key: "Escape", currentTarget: { querySelectorAll: () => [] }, preventDefault: vi.fn(), stopPropagation: vi.fn() };
    vi.stubGlobal("document", { activeElement: null });
    await act(() => renderer.root.findByProps({ role: "menu" }).props.onKeyDown(event));
    expect(event.stopPropagation).toHaveBeenCalledOnce();
    expect(renderer.root.findAllByProps({ role: "menu" })).toHaveLength(0);
  });
});


describe("actual notification timing", () => {
  it("shows measured event and publish latency without inventing camera latency", () => {
    resources({ health: { performance: { mqtt_to_recognition: { p95_ms: 543.2 }, confirmed_to_notification: { p95_ms: 12.4 } } }, "system-report": {} });
    const html = renderToStaticMarkup(<HealthPage />);
    expect(html).toContain("543 ms"); expect(html).toContain("12 ms");
    expect(html).toContain("מקבלת האירוע ב־MQTT");
    expect(html).toContain("עד הכנסה לתור הפרסום");
  });
});


describe("transient image delivery", () => {
  function Probe({ src }) { const image = useImageRetry(src); return <img src={image.url} data-failed={image.failed} onError={image.onError} />; }
  it("retries a not-yet-persisted image without reloading the page and stays bounded", async () => {
    vi.useFakeTimers();
    await act(() => { renderer = create(<Probe src="api/activity/new/image" />); });
    await act(() => renderer.root.findByType("img").props.onError());
    expect(renderer.root.findByType("img").props["data-failed"]).toBe(true);
    await act(() => vi.advanceTimersByTime(400));
    expect(renderer.root.findByType("img").props.src).toContain("faceid_retry=1");
    await act(() => renderer.root.findByType("img").props.onError());
    await act(() => vi.advanceTimersByTime(1200));
    expect(renderer.root.findByType("img").props.src).toContain("faceid_retry=2");
    await act(() => renderer.root.findByType("img").props.onError());
    expect(vi.getTimerCount()).toBe(0);
  });
  it("cancels a pending retry when switching to a different person's image", async () => {
    vi.useFakeTimers();
    await act(() => { renderer = create(<Probe src="person/alice.jpg" />); });
    await act(() => renderer.root.findByType("img").props.onError());
    await act(() => renderer.update(<Probe src="person/bob.jpg" />));
    await act(() => vi.advanceTimersByTime(2000));
    expect(renderer.root.findByType("img").props.src).toBe("person/bob.jpg");
    expect(renderer.root.findByType("img").props["data-failed"]).toBe(false);
    expect(vi.getTimerCount()).toBe(0);
  });
});

it("treats absent optional connections as unconfigured instead of faults", () => {
  resources({health:{engine:{providers:["CPU"]},mqtt:{configured:false,connected:false}},"system-report":{frigate:{configured:false,reachable:false},mqtt:{configured:false,connected:false}},users:{users:[]}});
  const healthHtml=renderToStaticMarkup(<HealthPage />);
  expect(healthHtml).not.toContain('class="bad"');
  expect(healthHtml).toContain('אופציונלי · לא הוגדר');
  const automationHtml=renderToStaticMarkup(<AutomationsPage />);
  expect(automationHtml).not.toContain('דורש טיפול');
  expect(automationHtml).toContain('MQTT אופציונלי');
});

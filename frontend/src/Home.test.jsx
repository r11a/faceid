import React from "react";
import { act, create } from "react-test-renderer";
import { afterEach, expect, it, vi } from "vitest";
import { DashboardPage } from "./pages/Home.jsx";
import { api } from "./api.js";
import { useResource } from "./hooks.js";
const viewerSession = { data: { role: 'viewer', enforced: true, tabs: ['dashboard', 'activity'] } };
vi.mock("./api.js", () => ({ api: vi.fn(), assetUrl: path => path, query: values => new URLSearchParams(Object.entries(values).filter(([,v]) => v !== "" && v != null)).toString() }));
vi.mock("./hooks.js", async original => ({ ...await original(), useResource: vi.fn() }));
vi.mock("./pages/Daily.jsx", () => ({ PersonEditor: () => null }));
vi.mock("./pages/Faces.jsx", () => ({ FaceExplorer: ({source, initialView}) => <div data-source={JSON.stringify(source)} data-view={initialView} /> }));
vi.mock("./EventVideo.jsx", () => ({ EventVideo: ({eventId}) => <video data-event={eventId} /> }));
vi.mock("./ui.jsx", async original => ({ ...await original(), Modal: ({children}) => <div>{children}</div> }));
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let renderer;
afterEach(async () => { if (renderer) await act(() => renderer.unmount()); renderer = null; vi.clearAllMocks(); vi.useRealTimers(); });
async function open() {
 useResource.mockReturnValue({data:{people:[{slug:"alice",name:"Alice",last_seen:1700000000,last_camera:"Door"}], recent:[{event_id:"e1",sample_id:"s1",person:"Alice",status:"recognized",camera:"Door",start_ts:1700000000}],cameras:["Door"],recent_total:1},reload:vi.fn()});
 await act(async () => {renderer=create(<DashboardPage navigate={vi.fn()} />);});
}
it.each([
 ["others_at_door", "עוד אנשים ליד הדלת"],
 ["same_person_at_door", "כבר נשלחה בקשה לאדם זה מהדלת"],
])("shows the reason for a held door request (%s) on the viewer dashboard", async (status, label) => {
 const event = {event_id:"e1", person:"Alice", status, camera:"Door", start_ts:1700000000};
 useResource.mockReturnValue({data:{people:[],recent:[event],cameras:["Door"],recent_total:1},reload:vi.fn()});
 await act(() => {renderer=create(<DashboardPage navigate={vi.fn()} session={viewerSession} />);});
 expect(JSON.stringify(renderer.toJSON())).toContain(label);
 expect(api).not.toHaveBeenCalled();
});
it('keeps viewer event playback available without gallery actions or protected timeline requests', async () => {
 const navigate = vi.fn();
 useResource.mockReturnValue({data:{people:[{slug:'alice',name:'Alice',photo:'media/persons/alice/face.jpg'}],recent:[{event_id:'e1',person:'Alice',status:'recognized',camera:'Door',start_ts:1700000000}],cameras:['Door']},reload:vi.fn()});
 await act(() => {renderer=create(<DashboardPage navigate={navigate} session={viewerSession} />);});
 const output=JSON.stringify(renderer.toJSON());
 expect(output).not.toContain('הוסף אדם');expect(output).not.toContain('פנים לא מזוהות');expect(output).not.toContain('מצא דומה בציר זמן');
 expect(renderer.root.findAllByType('img').some(n=>String(n.props.src).startsWith('media/persons/'))).toBe(false);
 expect(useResource.mock.calls.filter(([path])=>path.startsWith('faces/timeline')).every(([,options])=>options.enabled===false)).toBe(true);
 await act(() => renderer.root.findByProps({'aria-label':'נגן את קליפ האירוע'}).props.onClick());
 expect(renderer.root.findByType('video').props['data-event']).toBe('e1');
 await act(() => renderer.root.findAllByType('button').find(b=>b.children.includes('פרטי האירוע')).props.onClick());
 expect(navigate).toHaveBeenCalledWith('events?event=e1');
 expect(api).not.toHaveBeenCalled();
});
it("refreshes native event thumbnails when better evidence updates their revision", async () => {
 const event = {event_id:"faceid-door-1",updated_ts:100,status:"recognized",camera:"Door"};
 useResource.mockReturnValue({data:{people:[],recent:[event],cameras:["Door"]},reload:vi.fn()});
 await act(() => {renderer=create(<DashboardPage navigate={vi.fn()} />);});
 expect(renderer.root.findByProps({ alt: "תמונת האירוע · Door" }).props.src).toBe("api/activity/faceid-door-1/image?faceid_version=100");
 expect(renderer.root.findByProps({ className: "desk-event-row " }).findByType("img").props.src).toBe("api/activity/faceid-door-1/image?thumbnail=true&faceid_version=100");
 event.updated_ts=101;
 await act(() => renderer.update(<DashboardPage navigate={vi.fn()} />));
 expect(renderer.root.findByProps({ alt: "תמונת האירוע · Door" }).props.src).toBe("api/activity/faceid-door-1/image?faceid_version=101");
 expect(renderer.root.findByProps({ className: "desk-event-row " }).findByType("img").props.src).toBe("api/activity/faceid-door-1/image?thumbnail=true&faceid_version=101");
});

it("prioritizes original evidence and replaces the previous image immediately on selection", async () => {
 const events = [{ event_id: "alice", camera: "Door", start_ts: 1 }, { event_id: "bob", camera: "Gate", start_ts: 2 }];
 useResource.mockReturnValue({ data: { people: [], recent: events } });
 await act(() => { renderer = create(<DashboardPage navigate={vi.fn()} />); });
 const previous = renderer.root.findByProps({ alt: "תמונת האירוע · Gate" });
 expect(previous.props).toMatchObject({ src: "api/activity/bob/image", loading: "eager", fetchPriority: "high", decoding: "async" });
 expect(renderer.root.findByProps({ "aria-label": "אירועים" }).findAllByType("img").map(image => image.props.src))
   .toEqual(["api/activity/bob/image?thumbnail=true", "api/activity/alice/image?thumbnail=true"]);
 await act(() => renderer.root.findByProps({ "aria-label": "אירועים" }).findAllByType("button")[1].props.onClick());
 const selected = renderer.root.findByProps({ alt: "תמונת האירוע · Door" });
 expect(selected.props.src).toBe("api/activity/alice/image");
 expect(selected).not.toBe(previous);
 expect(renderer.root.findAllByProps({ alt: "תמונת האירוע · Gate" })).toHaveLength(0);
 expect(api).not.toHaveBeenCalled();
});

it("shows selected-image progress without accepting an older image's load event", async () => {
 const events = [{ event_id: "alice", camera: "Door", start_ts: 2 }, { event_id: "bob", camera: "Gate", start_ts: 1 }];
 useResource.mockReturnValue({ data: { people: [], recent: events } });
 await act(() => { renderer = create(<DashboardPage navigate={vi.fn()} />); });
 const stage = () => renderer.root.findByProps({ className: "desk-stage" });
 const aliceLoaded = stage().findByType("img").props.onLoad;
 expect(stage().props["aria-busy"]).toBe(true);
 expect(stage().findByProps({ role: "status" }).findByType("span").children).toEqual(["טוען תמונה…"]);
 await act(() => aliceLoaded());
 expect(stage().props["aria-busy"]).toBe(false);
 expect(stage().findAllByProps({ role: "status" })).toHaveLength(0);
 await act(() => renderer.root.findByProps({ "aria-label": "אירועים" }).findAllByType("button")[1].props.onClick());
 expect(stage().props["aria-busy"]).toBe(true);
 expect(stage().findByType("img").props.src).toBe("api/activity/bob/image");
 await act(() => aliceLoaded());
 expect(stage().props["aria-busy"]).toBe(true);
 await act(() => stage().findByType("img").props.onLoad());
 expect(stage().props["aria-busy"]).toBe(false);
 await act(() => aliceLoaded());
 expect(stage().props["aria-busy"]).toBe(false);
 await act(() => renderer.root.findByProps({ "aria-label": "אירועים" }).findAllByType("button")[0].props.onClick());
 expect(stage().props["aria-busy"]).toBe(true);
});

it("shows unavailability after an image failure and bounds automatic retries", async () => {
 vi.useFakeTimers();
 await open();
 const stage = () => renderer.root.findByProps({ className: "desk-stage" });
 await act(() => stage().findByType("img").props.onError());
 expect(stage().props["aria-busy"]).toBe(false);
 expect(stage().findAllByType("img")).toHaveLength(0);
 expect(stage().findByProps({ className: "desk-missing" }).findByType("span").children).toEqual(["תמונת האירוע אינה זמינה"]);
 await act(() => vi.advanceTimersByTime(400));
 expect(stage().props["aria-busy"]).toBe(true);
 expect(stage().findByType("img").props.src).toBe("api/activity/e1/image?faceid_retry=1");
 await act(() => stage().findByType("img").props.onLoad());
 expect(stage().props["aria-busy"]).toBe(false);
 await act(() => stage().findByType("img").props.onError());
 await act(() => vi.advanceTimersByTime(1200));
 expect(stage().props["aria-busy"]).toBe(true);
 expect(stage().findByType("img").props.src).toBe("api/activity/e1/image?faceid_retry=2");
 await act(() => stage().findByType("img").props.onError());
 await act(() => vi.advanceTimersByTime(10000));
 expect(stage().props["aria-busy"]).toBe(false);
 expect(stage().findAllByType("img")).toHaveLength(0);
 expect(stage().findAllByProps({ role: "status" })).toHaveLength(0);
 expect(vi.getTimerCount()).toBe(0);
});
it("keeps filters collapsed and sends combined filters to the server", async () => {
 await open();
 expect(renderer.root.findAllByProps({id:"home-event-filters"})).toHaveLength(0);
 await act(() => renderer.root.findByProps({"aria-label":"סינון אירועים"}).props.onClick());
 const selects=renderer.root.findAllByType("select");
 await act(() => selects[2].props.onChange({target:{value:"black"}}));
 await act(() => renderer.root.findAllByType("select")[3].props.onChange({target:{value:"Door"}}));
 const paths=useResource.mock.calls.map(call=>call[0]);
 expect(paths.some(path=>path.includes("watchlist=black")&&path.includes("camera=Door"))).toBe(true);
 await act(() => renderer.root.findByProps({"aria-label":"סינון אירועים"}).props.onClick());
 expect(renderer.root.findAllByProps({id:"home-event-filters"})).toHaveLength(0);
});
it("opens similarity timeline from an event without searching by recognized name", async () => {
 await open();
 await act(() => renderer.root.findAllByType("button").find(b=>b.props.className?.includes("desk-event-row")).props.onClick());
 await act(() => renderer.root.findAllByType("button").find(b=>b.children.includes("מצא דומה בציר זמן")).props.onClick());
 expect(renderer.root.findByProps({"data-view":"timeline"}).props["data-source"]).toBe(JSON.stringify({sample_id:"s1"}));
});

it("opens person details on the latest appearance and searches from its selected event", async () => {
 const person = {slug:"alice",name:"Alice",photo:"alice.jpg",last_seen:1700000000,last_camera:"Door"};
 const events = [{event_id:"latest",sample_id:"latest-face",camera:"Door",start_ts:1700000000},{event_id:"older",sample_id:"older-face",camera:"Gate",start_ts:1699990000}];
 useResource.mockImplementation(path => ({data:path.startsWith("faces/timeline") ? {events,total:61} : {people:[person],recent:[],cameras:["Door"]},reload:vi.fn()}));
 await act(() => {renderer=create(<DashboardPage navigate={vi.fn()} />);});
 await act(() => renderer.root.findAllByType("button").find(button=>button.children.includes("אנשים")).props.onClick());
 await act(() => renderer.root.findAllByType("button").find(button=>button.props.className?.includes("desk-person-row")).props.onClick());
 expect(renderer.root.findByProps({className:"home-sequence-sidebar"}).findByProps({className:"home-person-summary"}).findByType("b").children).toEqual(["Alice"]);
 expect(renderer.root.findByProps({className:"home-video-stage"}).findByType("img").props.src).toContain("latest/image");
 expect(renderer.root.findByProps({className:"home-route"}).findAllByType("img").map(image => image.props.src)).toEqual(["api/activity/older/image?thumbnail=true", "api/activity/latest/image?thumbnail=true"]);
 await act(() => renderer.root.findByProps({className:"home-route"}).findAllByType("button")[0].props.onClick());
 await act(() => renderer.root.findByProps({className:"text-button home-sequence-search"}).props.onClick());
 expect(renderer.root.findByProps({"data-view":"timeline"}).props["data-source"]).toBe(JSON.stringify({sample_id:"older-face"}));
 expect(renderer.root.findAllByProps({className:"home-sequence-sidebar"})).toHaveLength(0);
});

it("keeps history paging and resets the preview to the newest event on that page", async () => {
 const person = {slug:"alice",name:"Alice",last_seen:1700000000};
 useResource.mockImplementation(path => ({data:path.startsWith("faces/timeline") ? {events:path.includes("offset=60") ? [{event_id:"previous-page",start_ts:1699900000}] : [{event_id:"latest-page",start_ts:1700000000}],total:61} : {people:[person],recent:[]},reload:vi.fn()}));
 await act(() => {renderer=create(<DashboardPage navigate={vi.fn()} />);});
 await act(() => renderer.root.findAllByType("button").find(button=>button.children.includes("אנשים")).props.onClick());
 await act(() => renderer.root.findAllByType("button").find(button=>button.props.className?.includes("desk-person-row")).props.onClick());
 await act(() => renderer.root.findAllByType("button").find(button=>button.children.includes("אירועים קודמים")).props.onClick());
 expect(renderer.root.findByProps({className:"home-video-stage"}).findByType("img").props.src).toContain("previous-page/image");
 expect(renderer.root.findAllByType("button").filter(button=>button.children.includes("אירועים קודמים")).every(button=>button.props.disabled)).toBe(true);
 await act(() => renderer.root.findAllByType("button").find(button=>button.children.includes("אירועים חדשים יותר")).props.onClick());
 expect(renderer.root.findByProps({className:"home-video-stage"}).findByType("img").props.src).toContain("latest-page/image");
});

it("opens an unknown event video without forcing a face choice before the operator asks", async () => {
  useResource.mockReturnValue({ data: { people: [], recent: [{ event_id: "multi", status: "unknown", camera: "Gate" }] } });
  api.mockResolvedValue({ samples: [{ sample_id: "face-1" }, { sample_id: "face-2" }] });
  await act(() => { renderer = create(<DashboardPage navigate={vi.fn()} />); });
  await act(() => renderer.root.findByProps({ className: "desk-event-row " }).props.onClick());
  await act(() => renderer.root.findByProps({ "aria-label": "נגן את קליפ האירוע" }).props.onClick());
  expect(renderer.root.findByType("video").props["data-event"]).toBe("multi");
  expect(api).not.toHaveBeenCalled();
  await act(async () => { await renderer.root.findAllByType("button").find(b => b.children.includes("פרטים ורצף הופעות")).props.onClick(); });
  expect(api).toHaveBeenCalledWith("faces/event/multi", expect.anything());
  expect(renderer.root.findByProps({ className: "face-candidates" }).findAllByType("button")).toHaveLength(2);
});

it("renders unavailable queue data separately from measured daily recognition", async () => {
  useResource.mockReturnValue({ data: { summary: { events_24h: 23, recognized_24h: 9 }, recent: [], people: [] } });
  await act(() => { renderer = create(<DashboardPage navigate={vi.fn()} health={{ error: new Error("offline"), data: { queue: 4 } }} />); });
  expect(renderer.root.findByProps({ "aria-label": "סיכום פעילות" }).findAllByType("dd").map(node => node.children[0])).toEqual(["23", "9", "—"]);
  expect(renderer.root.findByProps({ role: "status" }).findByType("span").children).toContain("מצב החיבורים אינו זמין");
});

it("keeps an explicitly selected event in focus while a newer event arrives", async () => {
  const events = [{ event_id:"e1", status:"unknown", camera:"North", start_ts:3 }, { event_id:"e2", status:"unknown", camera:"West", start_ts:5 }];
  useResource.mockReturnValue({ data:{ recent:events, people:[] } });
  await act(() => { renderer=create(<DashboardPage navigate={vi.fn()} />); });
  await act(() => renderer.root.findByProps({ "aria-label":"אירועים" }).findAllByType("button")[1].props.onClick());
  events.push({ event_id:"e3", status:"unknown", camera:"South", start_ts:7 });
  await act(() => renderer.update(<DashboardPage navigate={vi.fn()} />));
  expect(renderer.root.findByProps({ alt:"תמונת האירוע · North" }).props.src).toContain("/e1/image");
});

it("does not warn about an optional unconfigured MQTT connection", async () => {
 useResource.mockReturnValue({data:{people:[],recent:[],cameras:[]},reload:vi.fn()});
 await act(() => {renderer=create(<DashboardPage health={{data:{mqtt:{configured:false,connected:false}}}} />);});
 expect(JSON.stringify(renderer.toJSON())).not.toContain("אין חיבור ל־MQTT");
});

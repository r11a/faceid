import React from "react";
import { act, create } from "react-test-renderer";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LiveGallery, lastRoute, matchLabel } from "./pages/LiveGallery.jsx";
import { MonitorPage } from "./pages/Monitor.jsx";

const fixtures = vi.hoisted(()=>({ rows:[], test:{}, setup:vi.fn(), reload:vi.fn(), api:vi.fn(), review:vi.fn(), recordings:true }));
vi.mock("./api.js",()=>({api:fixtures.api,assetUrl:s=>s, query:vi.fn(args=>new URLSearchParams(args).toString())}));
import { query } from "./api.js";
vi.mock("./pages/Daily.jsx",()=>({EventModal:"event-modal"}));
vi.mock("./pages/Setup.jsx",()=>({setupApi:fixtures.setup}));
vi.mock("./hooks.js",()=>({
  eventImageUrl:(row,options)=>row.event_id+(options.tile?"-tile":""),
  useImageRetry:url=>({url}),
  useResource:(path)=>({reload:fixtures.reload,data:path.startsWith("entry-review?")?fixtures.review(path):path==="setup/walk-test"?fixtures.test:
    path.startsWith("acquisition-")?{recordings:fixtures.recordings,cameras:["Door"],active:[],recent:[{event_id:"abc",camera:"Door",samples:2,timeline:[{stage:"qualifying_sample",elapsed_ms:85}]}]}:
    {events:path.includes("timeline=true")?fixtures.rows.filter(r=>!path.includes("person=")||r.person==="Anna").slice().reverse():fixtures.rows,cameras:["Door","Lobby"]}})
}));
globalThis.IS_REACT_ACT_ENVIRONMENT=true;
let renderer;
const mount=async component=>act(()=>{renderer=create(component)});
const words=node=>typeof node==="string"?node:(node.children||[]).map(words).join("");
const button=label=>renderer.root.findAllByType("button").find(b=>words(b).includes(label));
const click=async label=>act(async()=>{await button(label).props.onClick()});
beforeEach(()=>{
  fixtures.rows=[{event_id:"a",person:"Anna",camera:"Lobby",score:.762,start_ts:100},{event_id:"b",person:null,camera:"Door",start_ts:50}];
  fixtures.test={active:false};
  fixtures.recordings=true;
  vi.clearAllMocks();
  vi.stubGlobal("window",{ addEventListener:vi.fn(), removeEventListener:vi.fn() });
  vi.stubGlobal("location",{hash:""});
});
afterEach(async()=>{await act(()=>renderer?.unmount());vi.unstubAllGlobals()});
it("renders tiles, goes from a name to its history and keeps different identities apart",async()=>{
  await mount(<LiveGallery/>);
  expect(renderer.root.findAllByType("img")[0].props.src).toBe("a-tile");
  expect(words(button("Anna"))).toContain("0.76");
  expect(button("לא מזוהה")).toBeDefined();
  await click("Anna");
  await click("ציר הזמן של");
  expect(words(renderer.root)).toContain("ציר אישי");
  expect(words(renderer.root.findByProps({className:"ft-rows"}))).not.toContain("Door");
  await click("היסטוריית מעברים");
  expect(renderer.root.findByProps({className:"fi-history"}).findAllByType("button")).toHaveLength(1);
  await click("חזרה לחי");
  expect(button("Anna")).toBeDefined();
});
it("assigns the exact unknown event and does not write from a viewer session",async()=>{
  fixtures.api.mockResolvedValue({ok:true});
  await mount(<LiveGallery/>);
  await click("לא מזוהה");
  await act(()=>renderer.root.findByProps({"aria-label":"בחירת אדם"}).props.onChange({target:{value:"Anna"}}));
  await click("שמירת שיוך");
  expect(fixtures.api).toHaveBeenCalledWith("audit/b/ground-truth",{method:"POST",body:JSON.stringify({label:"Anna"})});
  await act(()=>renderer.update(<LiveGallery session={{data:{enforced:true,role:"viewer",tabs:["activity"]}}}/>));
  await click("לא מזוהה");
  expect(renderer.root.findByType("event-modal").props.readOnly).toBe(true);
});
it("opens grouped events including ties and starts playback only for a selected thumbnail",async()=>{
  fixtures.rows=Array.from({length:42},(_,i)=>({...fixtures.rows[0],event_id:"e"+i,start_ts:Date.now()/1000}));
  await mount(<LiveGallery/>);
  await click("ציר זמן");
  expect(renderer.root.findAllByType("video")).toHaveLength(0);
  const rail=renderer.root.findByProps({className:"ft-rail"});
  expect(words(rail)).toBe(words(rail.findByProps({className:"ft-cursor"})));
  const list=renderer.root.findByProps({className:"ft-rows"});
  expect(list.findAllByType("i")).toHaveLength(0);
  expect(words(list.findByProps({className:"ft-marker"}))).toBe("42");
  await act(()=>renderer.root.findByProps({className:"ft-marker"}).props.onClick());
  for (let i=0;i<2;i++) await act(()=>renderer.root.findAllByType("button").find(b=>words(b)==="הבא").props.onClick());
  const group=renderer.root.findAllByProps({className:"ft-rows"}).at(-1);
  expect(group.findAllByProps({className:"fi-thumb"})).toHaveLength(2);
  await act(()=>group.findAllByProps({className:"fi-thumb"})[1].props.onClick());
  expect(renderer.root.findByType("video").props.src).toContain("activity/e0/clip");
  await act(()=>renderer.root.findByProps({"aria-label":"אירוע קודם"}).props.onClick());
  expect(renderer.root.findAllByType("video")).toHaveLength(0);
});
it("holds the visual order during pause and catches up on resume",async()=>{
  await mount(<LiveGallery/>);
  await click("השהיה");
  fixtures.rows=[{event_id:"c",person:"Sue",camera:"Door",start_ts:140}];
  await act(()=>renderer.update(<LiveGallery/>));
  expect(button("Sue")).toBeUndefined();
  await click("חזרה לחי");
  expect(button("Sue")).toBeDefined();
});
it("requests separate returns only for the person view and opens each shot independently",async()=>{
  fixtures.rows.push({...fixtures.rows[0],event_id:"again",start_ts:35,occurrence:"presence_update"});
  await mount(<LiveGallery/>);
  expect(query).not.toHaveBeenCalledWith(expect.objectContaining({include_presence_updates:true}));
  await act(()=>renderer.root.findAllByProps({"aria-label":"ציר זמן אישי של Anna"})[0].props.onClick());
  await click("היסטוריית מעברים");
  expect(query).toHaveBeenCalledWith(expect.objectContaining({person:"Anna",wall:true,status:"recognized",include_presence_updates:true}));
  const rows=renderer.root.findByProps({className:"fi-history"}).findAllByType("button");
  expect(rows).toHaveLength(2);
  await act(()=>rows[1].props.onClick());
  expect(renderer.root.findByProps({className:"fi-full"}).findByType("img").props.src).toBe("again");
});
it("limits the recent sequence to five minutes and preserves returns at the same camera",()=>{
  const route=lastRoute([["A",800],["A",750],["B",590],["C",400]].map(([camera,start_ts])=>({camera,start_ts})));
  expect(route.map(r=>r.camera)).toEqual(["B","A","A"]);
  expect(matchLabel({score:.87})).toEqual("לא מזוהה");
  expect(matchLabel({person:"Alex",score:null,verified:1})).toEqual("אימות ידני");
});
it("observes without enabling a preview or starting a walk on mount", async()=>{
  await mount(<MonitorPage/>);
  expect(words(renderer.root)).toContain("דגימה התקבלה");
  expect(renderer.root.findAllByType("img")).toHaveLength(0);
  expect(fixtures.setup).not.toHaveBeenCalled();
  await click("הצגת מעקב פנים");
  expect(renderer.root.findAllByType("img").map(x=>x.props.src)).toContain("api/acquisition-diagnostics/operational-preview/abc/associated?v=0");
  expect(fixtures.setup).not.toHaveBeenCalled();
  await click("התחלת בדיקה");
  expect(fixtures.setup).toHaveBeenCalledWith("walk-test",{camera:"Door",seconds:120});
});
it("only stops the selected walk by its original start time", async()=>{
  fixtures.test={active:true,camera:"Door",started_at:55};
  await mount(<MonitorPage/>);
  await click("סיום בדיקה");
  expect(fixtures.setup).toHaveBeenCalledWith("walk-test/stop",{camera:"Door",started_at:55});
});

const admin = {data:{enforced:true, role:"admin"}};
const change = async (label,value)=>act(()=>renderer.root.findByProps({"aria-label":label}).props.onChange({target:{value}}));
const clip = {id:"test:1",start_ts:100,end_ts:130,has_clip:false,matches:[],label:null};
const review = async events=>{
  fixtures.review.mockReturnValue({events,summary:{entries:0,correct:0,missed:0,wrong:0,unknown:0,reviewed:0,unmatched:1}});
  await mount(<MonitorPage session={admin}/>);
  expect(fixtures.review).not.toHaveBeenCalled();
  await click("כניסות מהקלטות");
};

it("keeps recording review private to admins and never loads clips in the background",async()=>{
  await mount(<MonitorPage session={{data:{enforced:true,role:"viewer",tabs:["monitor"]}}}/>);
  expect(button("כניסות מהקלטות")).toBeUndefined();
  expect(fixtures.review).not.toHaveBeenCalled();
  expect(renderer.root.findAllByType("video")).toHaveLength(0);
});
it("offers no recording review where FaceID runs without Frigate",async()=>{
  fixtures.recordings=false;
  await mount(<MonitorPage session={admin}/>);
  expect(button("כניסות מהקלטות")).toBeUndefined();
  expect(button("התחלת בדיקה")).toBeDefined();
});
it("reviews a recording without a FaceID event and counts explicit entries only",async()=>{
  await review([clip]);
  await change("מקור הבדיקה","recordings");
  const url=new URL(fixtures.review.mock.lastCall[0],"https://example.invalid");
  expect(url.searchParams.get("recordings")).toBe("true");
  expect(+url.searchParams.get("before")-url.searchParams.get("after")).toBe(1800);
  expect(+url.searchParams.get("before")%30).toBe(0);
  expect(renderer.root.findByType("video").props).toMatchObject({preload:"none",src:"api/entry-review/test%3A1/clip?camera=Door"});
  expect(renderer.root.findByProps({value:"correct"}).props.disabled).toBe(true);
  expect(fixtures.api).not.toHaveBeenCalled();
  await change("סיווג 1","missed");
  await click("אדם נוסף");
  await change("סיווג 2","unknown");
  await click("שמירת הסיווג");
  expect(fixtures.api).toHaveBeenCalledWith("entry-review/test%3A1?camera=Door",expect.objectContaining({
    method:"POST", headers:expect.objectContaining({"X-FaceID-Setup":"1"}),
    body:JSON.stringify({label:"missed",extra_labels:["unknown"]})
  }));
  expect(fixtures.reload).toHaveBeenCalled();
  expect(fixtures.setup).not.toHaveBeenCalled();
});
it("lets an unmatched recording open the adjacent confirmation without assigning it to both slots",async()=>{
  const later={...clip,id:"later",start_ts:130,end_ts:160,coverage_seconds:30,
    matches:[{ts:130.2,event_id:"edge",person:"Anna",status:"recognized"}]};
  await review([later,{...clip,coverage_seconds:30}]);
  await change("מקור הבדיקה","recordings");
  await click("ללא שם מאושר");
  expect(words(renderer.root)).not.toContain("Anna");
  expect(renderer.root.findByProps({value:"correct"}).props.disabled).toBe(true);
  expect(renderer.root.findAllByType("video")).toHaveLength(1);
  await click("לקטע שאחרי");
  expect(renderer.root.findByType("video").props.src).toContain("/later/clip");
  expect(words(renderer.root)).toContain("Anna");
  expect(renderer.root.findByProps({value:"correct"}).props.disabled).toBe(false);
  expect(fixtures.api).not.toHaveBeenCalled();
});
it("does not suggest adjacent names across a missing recording or in person event mode",async()=>{
  const next={...clip,id:"next",start_ts:160,end_ts:190,coverage_seconds:30,
    matches:[{ts:160,event_id:"outside",person:"Anna",status:"recognized"}]};
  await review([{...clip,coverage_seconds:30},next]);
  await change("מקור הבדיקה","recordings");
  expect(button("לקטע שאחרי")).toBeUndefined();
  fixtures.review.mockReturnValue({events:[clip,{...next,start_ts:130}],summary:{}});
  await change("מקור הבדיקה","events");
  expect(button("לקטע שאחרי")).toBeUndefined();
});
it("isolates recording classes from matched labels and allows clearing a previous review",async()=>{
  await review([{...clip,label:"correct",matches:[{ts:102,event_id:"local",person:"Anna",status:"recognized"}]}]);
  expect(words(renderer.root)).toContain("Anna");
  expect(renderer.root.findByProps({value:"correct"}).props.disabled).toBe(false);
  await click("ביטול הסיווג");
  expect(fixtures.api).toHaveBeenCalledWith(expect.any(String),expect.objectContaining({
    body:JSON.stringify({label:"clear",extra_labels:[]})
  }));
  await click("כניסות מהקלטות");
  expect(renderer.root.findAllByType("video")).toHaveLength(0);
});
it("shows recording gaps, guards proposed names and leaves failures unclassified",async()=>{
  await review([{...clip,coverage_seconds:12,matches_truncated:true,matches:[{ts:101,event_id:"uncertain",status:"ambiguous",person:"NotConfirmed"}]}]);
  expect(words(renderer.root)).toContain("נשמרו 12 מתוך 30 שניות");
  expect(words(renderer.root)).toContain("רק חלק מאירועי FaceID");
  expect(words(renderer.root)).not.toContain("NotConfirmed");
  expect(renderer.root.findByProps({value:"wrong"}).props.disabled).toBe(true);
  await act(()=>renderer.root.findByType("video").props.onError());
  expect(words(renderer.root)).toContain("ההקלטה אינה זמינה");
  expect(fixtures.api).not.toHaveBeenCalled();
  await change("סיווג 1","unclear");
  fixtures.api.mockRejectedValueOnce(new Error("יש לרענן את רשימת ההקלטות"));
  await click("שמירת הסיווג");
  expect(words(renderer.root)).toContain("יש לרענן את רשימת ההקלטות");
  expect(fixtures.reload).not.toHaveBeenCalled();
});

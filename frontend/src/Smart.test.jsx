import React from "react";
import { act, create } from "react-test-renderer";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LiveGallery, lastRoute, matchLabel } from "./pages/LiveGallery.jsx";
import { MonitorPage } from "./pages/Monitor.jsx";

const fixtures = vi.hoisted(()=>({ rows:[], test:{}, setup:vi.fn(), reload:vi.fn() }));
vi.mock("./api.js",()=>({assetUrl:s=>s, query:vi.fn(args=>new URLSearchParams(args).toString())}));
import { query } from "./api.js";
vi.mock("./pages/Daily.jsx",()=>({EventModal:"event-modal"}));
vi.mock("./pages/Setup.jsx",()=>({setupApi:fixtures.setup}));
vi.mock("./hooks.js",()=>({
  eventImageUrl:(row,options)=>row.event_id+(options.tile?"-tile":""),
  useImageRetry:url=>({url}),
  useResource:(path)=>({reload:fixtures.reload,data:path==="setup/walk-test"?fixtures.test:
    path.startsWith("acquisition-")?{cameras:["Door"],active:[],recent:[{event_id:"abc",camera:"Door",samples:2,timeline:[{stage:"qualifying_sample",elapsed_ms:85}]}]}:
    {events:fixtures.rows,cameras:["Door","Lobby"]}})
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
  expect(renderer.root.findByProps({className:"fi-history"}).findAllByType("button")).toHaveLength(1);
  await click("חזרה לחי");
  expect(button("Anna")).toBeDefined();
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
  await click("Anna");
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

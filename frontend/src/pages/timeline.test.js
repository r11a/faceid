import {expect,it,vi} from "vitest";
import {api} from "../api.js";
import {activityWindow,bands,entryText,fetchDay,nearest,sequences,timeWindow,tone,dateKey,midnight,statusText} from "./timeline.js";
it("keeps identity, entry proof, relay and sensor separate",()=>{
  const row={person:"Alex",liveness_status:"entry_incomplete"};
  expect(tone(row)).toBe("unknown");
  expect(statusText(row)).not.toContain("מאושר");
  expect(entryText(row)).toContain("לא נשלחה");
  const relay={...row,liveness_status:"live",access_state:"relay_activated"};
  expect(entryText(relay)).toContain("פתיחת הדלת לא אומתה");
  expect(entryText({...relay,door_open_confirmed:true})).toContain("פתיחת הדלת אומתה");
});
vi.mock("../api.js",()=>({api:vi.fn(),query:args=>new URLSearchParams(args).toString()}));

it("uses local calendar days and clamps zoom at midnight",()=>{
  expect(dateKey(midnight("2028-03-01",-1))).toBe("2028-02-29");
  const day=timeWindow("2026-10-25",0);
  expect(day.end).toBe(+new Date(2026,9,26)/1000);
  expect(timeWindow("2026-10-25",3600,day.start+1)).toEqual({start:day.start,end:day.start+3600});
  expect(timeWindow("2026-10-25",3600,day.end-1).end).toBe(day.end);
});
it("groups mixed outcomes without losing any event or suggesting blocked access was granted",()=>{
  const rows=[{start_ts:1},{start_ts:1,person:"A"},{start_ts:2,person:"B",blocked:"access_denied"},{updated_ts:99}];
  const groups=bands(rows,{start:1,end:99},12);
  expect(groups).toHaveLength(1);
  expect(groups[0].size).toBe(3);
  expect(sequences(rows).map(g=>g.size)).toEqual([1,1,1,1]);
  expect(tone(rows[2])).toBe("blocked");
  expect(nearest(rows,-1)).toBe(0);
  expect(nearest(rows,97)).toBe(3);
});
it("fits a short active period and keeps day edges inside the selected date",()=>{
  const day={start:0,end:86400};
  const active=activityWindow([{start_ts:8*3600},{start_ts:13*3600}],day);
  expect(active.start).toBeGreaterThan(7*3600);
  expect(active.end).toBeLessThan(14*3600);
  expect(activityWindow([{start_ts:0}],day)).toEqual({start:0,end:300});
  expect(activityWindow([{start_ts:86399}],day)).toEqual({start:86100,end:86400});
});
it("keeps short runs together but splits camera, identity, status and long pauses",()=>{
  const rows=[0,12,42,82,120,121,180,190,210,211].map((start_ts,i)=>({
    start_ts,camera:i>=7?"Face":"Axis",person:i>=8?"B":"A",blocked:i===9?"access_denied":null
  }));
  expect(sequences(rows).map(g=>g.size)).toEqual([5,1,1,1,1,1]);
});
it("follows stable cursors with the same abort signal and no arbitrary page cutoff",async()=>{
  const options={signal:new AbortController().signal};
  api.mockResolvedValueOnce({events:[{event_id:"b&=",start_ts:5}],more:true})
     .mockResolvedValueOnce({events:[{event_id:"a",start_ts:5}]});
  const data=await fetchDay("activity?timeline=true",options);
  expect(api).toHaveBeenLastCalledWith("activity?timeline=true&before_ts=5&before_id=b%26%3D",options);
  expect(data.events.map(e=>e.event_id)).toEqual(["a","b&="]);
});

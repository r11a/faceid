import {expect,it,vi} from "vitest";
import {api} from "../api.js";
import {bands,fetchDay,nearest,timeWindow,tone,dateKey,midnight} from "./timeline.js";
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
  expect([...groups[0].colors]).toEqual(["unknown","known","blocked"]);
  expect(tone(rows[2])).toBe("blocked");
  expect(nearest(rows,-1)).toBe(0);
  expect(nearest(rows,97)).toBe(3);
});
it("follows stable cursors with the same abort signal and no arbitrary page cutoff",async()=>{
  const options={signal:new AbortController().signal};
  api.mockResolvedValueOnce({events:[{event_id:"b&=",start_ts:5}],more:true})
     .mockResolvedValueOnce({events:[{event_id:"a",start_ts:5}]});
  const data=await fetchDay("activity?timeline=true",options);
  expect(api).toHaveBeenLastCalledWith("activity?timeline=true&before_ts=5&before_id=b%26%3D",options);
  expect(data.events.map(e=>e.event_id)).toEqual(["a","b&="]);
});

import { expect, it, vi } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { doorStatus, VisitAccess } from "./pages/Daily.jsx";

vi.mock("./api.js", () => ({ api: vi.fn(), assetUrl: path => path, query: () => "" }));

const seen = (...statuses) => statuses.map(status => ({ status }));

const earlier = {request_id:"one",face_event_id:"arrival",state:"relay_activated",ts:1700000000,result:'{"door_open_confirmed":false}'};
const display = (data, error) => renderToStaticMarkup(<VisitAccess eventId="repeat" camera="Gate"
  observations={seen("door_request_not_sent")} access={{data,error}}/>);

it("keeps an earlier relay result separate from the displayed failed follow-up", () => {
  const html = display({visit_count:2,attempts:[earlier]});
  expect(html).toContain("בזיהוי אחר בביקור");
  expect(html).toContain("הבקר דיווח על הפעלת הממסר");
  expect(html).toContain("פתיחת הדלת לא אומתה");
  expect(html).toContain("לא נאספו מספיק תמונות חיות");
});

it("labels receipt latency separately from physical opening", () => {
  const result = {faceid_timing_ms:{first_response:96,last_response:3470},door_open_confirmed:false};
  const row = {...earlier,face_event_id:"repeat",result};
  const html = display({attempts:[row]});
  expect(html).toContain("96 מ״ש");
  expect(html).toContain("3.47 שנ׳");
  expect(html).toContain("פתיחת הדלת לא אומתה");
  expect(display({attempts:[{...row,state:"denied"}]})).not.toContain("3.47");
});

it("never borrows a relay from a global log or stale response", () => {
  expect(display({attempts:[earlier]})).not.toContain("ממסר");
  expect(display({visit_count:2,attempts:[earlier]}, new Error())).not.toContain("ממסר");
  const both = display({visit_count:2,attempts:[{request_id:"two",face_event_id:"repeat",state:"denied"}, earlier]});
  expect(both).toContain("הגישה נדחתה");
  expect(both).toContain("הפעלת הממסר");
  expect(both).not.toContain("לא נאספו");
});

it("says why no door request was sent instead of calling it denied", () => {
  expect(doorStatus(seen("recognized", "door_request_not_sent"), "Door", ["Door"])).toBe("לא נשלחה בקשה לדלת: לא נאספו מספיק תמונות חיות");
  expect(doorStatus(seen("recognized", "door_request_failed"), "Door", ["Door"])).toBe("הבקשה לדלת לא נשלחה ל־Access1");
  expect(doorStatus(seen("recognized", "same_person_at_door"), "Door", ["Door"])).toBe("כבר נשלחה בקשה לאדם זה מהדלת");
});

it("names a camera that is on no door only when Access1 sent its door list", () => {
  expect(doorStatus(seen("recognized"), "Yard", ["Door"])).toBe("המצלמה אינה מקושרת לדלת");
  for (const list of [null, undefined]) expect(doorStatus(seen("recognized"), "Yard", list)).toBe("אין תוצאת כניסה לאירוע ברשומות האחרונות");
  expect(doorStatus(undefined, undefined, ["Door"])).toBe("אין תוצאת כניסה לאירוע ברשומות האחרונות");
});

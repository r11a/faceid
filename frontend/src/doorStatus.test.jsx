import { expect, it, vi } from "vitest";
import { doorStatus } from "./pages/Daily.jsx";

vi.mock("./api.js", () => ({ api: vi.fn(), assetUrl: path => path, query: () => "" }));

const seen = (...statuses) => statuses.map(status => ({ status }));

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

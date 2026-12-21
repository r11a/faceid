import { expect, it } from 'vitest';
import { decision } from './ui.jsx';

it('labels the door observations the server records', () => {
  expect(decision.others_at_door).toEqual(['עוד אנשים ליד הדלת', 'info']);
  expect(decision.same_person_at_door).toEqual(['כבר נשלחה בקשה לאדם זה מהדלת', 'info']);
});

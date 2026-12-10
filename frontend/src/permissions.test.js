import { expect, it } from 'vitest';
import { hasPermission } from './permissions.js';

it('preserves optional legacy components but rejects unresolved supplied sessions', () => {
  expect(hasPermission(undefined, 'users')).toBe(true);
  for (const session of [null, {}, { loading: true }, { data: { role: 'admin' }, error: new Error('offline') }]) expect(hasPermission(session, 'users')).toBe(false);
});
it('honors enforced tabs and keeps administrator-only capabilities separate', () => {
  const viewer = { data: { enforced: true, role: 'viewer', tabs: ['dashboard', 'activity', '*'] } };
  expect(hasPermission(viewer, 'dashboard')).toBe(true);
  expect(hasPermission(viewer, 'users')).toBe(false);
  expect(hasPermission(viewer, '*')).toBe(false);
  expect(hasPermission({ data: { enforced: true, role: 'admin', tabs: [] } }, '*')).toBe(true);
  expect(hasPermission({ data: { enforced: false, role: 'viewer' } }, 'users')).toBe(true);
});

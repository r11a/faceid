import React from 'react';
import { act, create } from 'react-test-renderer';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { BotsPage } from './Bots.jsx';

const { api, resources } = vi.hoisted(() => ({ api: vi.fn(), resources: {} }));
vi.mock('../api.js', () => ({ api }));
vi.mock('../hooks.js', () => ({ useResource: (path, options = {}) => options.enabled === false
  ? { data: null, loading: false, error: null, reload: vi.fn() } : resources[path] }));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let view;
const text = node => !node ? '' : typeof node === 'string' ? node : (node.children || []).map(text).join('');
const resource = data => ({ data, loading: false, error: null, reload: vi.fn(), setData: vi.fn() });
const data = () => ({ config: {
  telegram: { enabled: false, allowed_senders: ['12345'], bot_token_configured: true },
  whatsapp: { enabled: false, allowed_senders: ['972501234567'], phone_number_id: '55555', api_version: 'v27.0',
    access_token_configured: true, app_secret_configured: true, verify_token_configured: true },
}, status: { telegram: { state: 'disabled' }, whatsapp: { state: 'disabled' } }, webhook_path: '/api/bots/whatsapp/webhook' });
const mount = async () => { await act(() => { view = create(<BotsPage />); }); };
const click = async label => { await act(async () => view.root.findAllByType('button').find(n => text(n) === label || n.props['aria-label'] === label).props.onClick()); };
const change = async (label, value, type = 'value') => { await act(() => view.root.findByProps({ 'aria-label': label }).props.onChange({ target: { [type]: value } })); };

beforeEach(() => {
  api.mockReset().mockResolvedValue(data());
  resources.bots = resource(data());
  resources['bots/registrations'] = resource({ registrations: [] });
  resources['access/policy'] = resource({ enabled: false, roles: {}, assignments: { 'ha-user': 'viewer' } });
  resources['access/users'] = resource({ users: [{ id: 'ha-user', name: 'Ronen', is_admin: false }, { id: 'ha-admin', name: 'Admin', is_admin: true }] });
});
afterEach(async () => { if (view) await act(() => view.unmount()); view = null; });

it('shows provider status without treating saved credentials as an active connection', async () => {
  await mount();
  expect(text(view.toJSON())).toContain('רישום דרך הודעות');
  expect(text(view.root)).toContain('כבוי');
  expect(text(view.root)).not.toContain('החיבור פעיל');
  expect(view.root.findByProps({ 'aria-label': 'מפתח Telegram' }).props.value).toBe('');
  expect(api).not.toHaveBeenCalled();
});
it('saves only the chosen provider and preserves blank saved secrets', async () => {
  await mount();
  await change('שולחים מורשים ב־Telegram', '12345, 67890\n12345');
  await change('הפעלת Telegram', true, 'checked');
  await click('שמירת Telegram');
  expect(api).toHaveBeenCalledWith('bots/config', expect.objectContaining({ method: 'POST', headers: { 'X-FaceID-Setup': '1' } }));
  expect(JSON.parse(api.mock.calls[0][1].body)).toEqual({ telegram: { enabled: true, allowed_senders: ['12345', '67890'] } });
});
it('requires an explicit request to clear a retained secret', async () => {
  await mount();
  await change('מחיקת מפתח Telegram', true, 'checked');
  await click('שמירת Telegram');
  expect(JSON.parse(api.mock.calls[0][1].body)).toEqual({ telegram: { enabled: false, allowed_senders: ['12345'] }, clear_secrets: ['telegram.bot_token'] });
});
it('saves WhatsApp Cloud API setup with the configured version and sender allowlist', async () => {
  await mount(); await click('WhatsApp');
  await change('מזהה מספר WhatsApp', '88888');
  await change('אסימון WhatsApp', 'replacement-secret');
  await click('שמירת WhatsApp');
  expect(JSON.parse(api.mock.calls[0][1].body)).toEqual({ whatsapp: { enabled: false, allowed_senders: ['972501234567'], phone_number_id: '88888', api_version: 'v27.0', access_token: 'replacement-secret' } });
  expect(view.root.findByProps({ 'aria-label': 'אסימון WhatsApp' }).props.value).toBe('');
  expect(text(view.root)).not.toContain('replacement-secret');
  expect(text(view.root)).toContain('WhatsApp Business Cloud API');
});
it('does not activate a provider without an authorized sender', async () => {
  await mount(); await change('שולחים מורשים ב־Telegram', ''); await change('הפעלת Telegram', true, 'checked'); await click('שמירת Telegram');
  expect(api).not.toHaveBeenCalled();
  expect(text(view.root)).toContain('יש להגדיר לפחות שולח מורשה אחד');
});
it('keeps a failed save visible and retries without losing the form', async () => {
  api.mockRejectedValueOnce(new Error('offline')).mockResolvedValue(data());
  await mount(); await change('שולחים מורשים ב־Telegram', '67890'); await click('שמירת Telegram');
  expect(text(view.root)).toContain('השמירה לא הושלמה');
  expect(view.root.findByProps({ 'aria-label': 'שולחים מורשים ב־Telegram' }).props.value).toBe('67890');
  await click('שמירת Telegram'); expect(text(view.root)).toContain('ההגדרות נשמרו');
});
it('handles loading and administrator denial without showing editable controls', async () => {
  resources.bots = { ...resource(null), loading: true }; await mount(); expect(text(view.root)).toContain('טוען חיבורי הודעות');
  resources.bots = { ...resource(null), error: Object.assign(new Error('denied'), { status: 403 }) };
  await act(() => view.update(<BotsPage />)); expect(text(view.root)).toContain('נדרש מנהל Home Assistant');
  expect(view.root.findAllByType('input')).toHaveLength(0);
});
it('distinguishes saved identities from pending permissions and unavailable history', async () => {
  resources['bots/registrations'].data.registrations = [{ id: 'one', provider: 'telegram', kind: 'person', name: 'Ronen', state: 'permissions_pending', identity_id: 'ronen', created_at: 1000 }];
  await mount(); expect(text(view.root)).toContain('ממתין לאישור הרשאות');
  expect(text(view.root)).not.toContain('הכניסה אושרה');
  resources['bots/registrations'].error = new Error('history offline');
  await act(() => view.update(<BotsPage />)); expect(text(view.root)).toContain('היסטוריית הרישום אינה זמינה');
  expect(view.root.findByProps({ 'aria-label': 'מפתח Telegram' })).toBeTruthy();
  expect(text(view.root)).not.toContain('Ronen');
});
it('retains an edited form during a failed background status refresh without claiming current status', async () => {
  await mount(); await change('שולחים מורשים ב־Telegram', '98765');
  resources.bots.error = new Error('offline');
  await act(() => view.update(<BotsPage />));
  expect(view.root.findByProps({ 'aria-label': 'שולחים מורשים ב־Telegram' }).props.value).toBe('98765');
  expect(text(view.root)).toContain('מצב החיבור אינו מעודכן');
});
it('requires an explicit save to enforce interface permissions', async () => {
  await mount();
  await act(() => view.root.findByProps({ className: 'bot-access-details' }).props.onToggle({ currentTarget: { open: true } }));
  await change('אכיפת הרשאות בממשק', true, 'checked');
  expect(api).not.toHaveBeenCalled();
  await click('שמירת מדיניות הרשאות');
  expect(api).toHaveBeenCalledWith('access/policy', expect.objectContaining({ method: 'POST', headers: { 'X-FaceID-Setup': '1' }, body: JSON.stringify({ enabled: true }) }));
});
it('manages an existing HA account and never offers administrator elevation for ordinary accounts', async () => {
  resources['access/policy'].data.enabled = true;
  await mount();
  await act(() => view.root.findByProps({ className: 'bot-access-details' }).props.onToggle({ currentTarget: { open: true } }));
  await change('חשבון Home Assistant', 'ha-user');
  const roles = view.root.findByProps({ 'aria-label': 'הרשאה בממשק' });
  expect(roles.findAllByType('option').map(n => n.props.value)).not.toContain('admin');
  await change('הרשאה בממשק', 'operator'); await click('עדכון הרשאה');
  expect(api).toHaveBeenCalledWith('access/assignments', expect.objectContaining({ body: JSON.stringify({ user_id: 'ha-user', role: 'operator' }) }));
  await change('הרשאה בממשק', ''); await click('עדכון הרשאה');
  expect(api).toHaveBeenCalledWith('access/assignments', expect.objectContaining({ body: JSON.stringify({ user_id: 'ha-user', role: null }) }));
});
it('accepts official WhatsApp business-scoped sender IDs without allowing them as Telegram IDs', async () => {
  await mount(); await click('WhatsApp'); await change('שולחים מורשים ב־WhatsApp', 'IL.ABC123'); await click('שמירת WhatsApp');
  expect(JSON.parse(api.mock.calls[0][1].body).whatsapp.allowed_senders).toEqual(['IL.ABC123']);
  api.mockClear(); await click('Telegram'); await change('שולחים מורשים ב־Telegram', 'IL.ABC123'); await click('שמירת Telegram'); expect(api).not.toHaveBeenCalled();
});
it('shows scheduled guest role validity and revokes temporary grants without a permanent assignment', async () => {
  resources['access/policy'].data = { enabled: true, assignments: {}, temporary_assignments: {
    'ha-user': { registration: { guest_id: 'guest-one', role: 'viewer', valid_from: 2000000000, valid_until: 2000003600 } },
  } };
  await mount();
  await act(() => view.root.findByProps({ className: 'bot-access-details' }).props.onToggle({ currentTarget: { open: true } }));
  await change('חשבון Home Assistant', 'ha-user');
  expect(text(view.root)).toContain('הרשאת אורח מתוזמנת');
  expect(text(view.root)).toContain('שינוי השיוך מחליף גם את הרשאות האורח הזמניות של החשבון');
  await click('ביטול כל שיוכי ההרשאות');
  expect(api).toHaveBeenCalledWith('access/assignments', expect.objectContaining({ body: JSON.stringify({ user_id: 'ha-user', role: null }) }));
});
it('reports interface and entry grants separately and explicitly retries pending grants', async () => {
  resources['bots/registrations'].data.registrations = [{ id: 'one', provider: 'telegram', kind: 'person', name: 'Ronen', state: 'permissions_pending', created_at: 1000,
    permissions: { ui: { state: 'applied', role: 'operator' }, access1: { state: 'pending', reason: 'unavailable' } } }];
  await mount();
  expect(text(view.root)).toContain('ממשק FaceID · תפעול · שיוך נשמר');
  expect(text(view.root)).toContain('כניסה Access1 · ממתין לאישור');
  await click('ניסיון נוסף להרשאות של Ronen');
  expect(api).toHaveBeenCalledWith('bots/registrations/one/retry-permissions', expect.objectContaining({ method: 'POST', headers: { 'X-FaceID-Setup': '1' }, body: '{}' }));
  expect(resources['bots/registrations'].reload).toHaveBeenCalled();
});

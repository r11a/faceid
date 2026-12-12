import React from 'react';
import { act, create } from 'react-test-renderer';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { CameraCheck } from './CameraCheck.jsx';
const { api, preview } = vi.hoisted(() => ({ api: vi.fn(), preview: { ready: true } }));
vi.mock('../api.js', () => ({ api, assetUrl: p => p }));
vi.mock('./Security.jsx', () => ({ LiveFrame: props => {
  React.useEffect(() => { props.onFrameState?.(preview.ready); }, [props.onFrameState]);
  return <live-picture {...props} />;
} }));
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let view, props;
const text = n => typeof n === 'string' ? n : (n.children || []).map(text).join('');
const click = async label => { await act(async () => view.root.findAllByType('button').find(n => text(n) === label).props.onClick()); };
const mount = async () => { await act(async () => { view = create(<CameraCheck {...props} />); }); };
beforeEach(() => {
  api.mockReset().mockResolvedValue({});
  preview.ready = true;
  props = { camera: 'front/door', profile: { role: 'entry', enabled: true }, direct: false,
    setup: vi.fn().mockResolvedValue({ started_at: 100, ok: true, recommendation: { gpu_decode: true, decode_width: 1280, decode_step: 3 } }),
    onSaved: vi.fn(), onClose: vi.fn(), advanced: <span>service details</span>,
    walkTest: { data: { active: false, camera: null, results: [] }, reload: vi.fn() } };
});
afterEach(async () => { if (view) await act(() => view.unmount()); view = null; });
it('uses one camera journey and saves the selected purpose without changing access policy', async () => {
  await mount();
  expect(props.setup).not.toHaveBeenCalled();
  const choice = view.root.findByProps({ 'aria-label': 'שימוש במצלמה' });
  await act(() => choice.props.onChange({ target: { value: 'observation' } }));
  await click('המשך לתמונה');
  expect(props.setup).toHaveBeenCalledWith('cameras/front%2Fdoor/probe', {});
  expect(api).not.toHaveBeenCalled();
  await act(() => view.root.findByProps({'aria-label':'שמירת המלצת עיבוד'}).props.onChange({target:{checked:true}}));
  await click('התמונה נכונה — שמירה והמשך');
  expect(props.setup).toHaveBeenCalledWith('cameras/front%2Fdoor/role', { role: 'observation' });
  expect(props.setup).toHaveBeenCalledWith('apply', { cameras: { 'front/door': { gpu_decode: true, decode_width: 1280, decode_step: 3 } } });
  expect(props.setup).toHaveBeenCalledWith('cameras/front%2Fdoor/validate', {});
  expect(text(view.root)).toContain('עבור מול המצלמה');
});
it('does not declare success from an empty or expired walk test', async () => {
  await mount(); await click('המשך לתמונה'); await click('התמונה נכונה — שמירה והמשך');
  await click('התחל בדיקת זיהוי');
  expect(props.setup).toHaveBeenCalledWith('walk-test', { camera: 'front/door', seconds: 120 });
  expect(text(view.root)).not.toContain('הבדיקה הצליחה');
});
it('only displays results belonging to this camera after starting or resuming its check', async () => {
  props.walkTest.data = { active: false, camera: 'other', results: [{ person: 'Someone', event_id: 'old' }] };
  await mount(); await click('המשך לתמונה'); await click('התמונה נכונה — שמירה והמשך');
  expect(text(view.root)).not.toContain('Someone');
  props.walkTest.data = { active: true, camera: 'front/door', started_at: 100, remaining_seconds: 60,
    results: [{ person: 'Ronen', event_id: 'new', recognized_after_seconds: 1.6, liveness_confirmed: true }] };
  await act(() => view.update(<CameraCheck {...props} />));
  expect(text(view.root)).toContain('Ronen');
  expect(text(view.root)).toContain('הבדיקה הצליחה');
  expect(text(view.root)).not.toContain('הדלת נפתחה');
  await click('סיום וחזרה למצלמות');
  expect(props.setup).toHaveBeenCalledWith('walk-test/stop', { camera: 'front/door', started_at: 100 });
  expect(props.onClose).toHaveBeenCalledOnce();
});
it('keeps the current step and gives a retry after saving fails', async () => {
  await mount(); await click('המשך לתמונה');
  await act(() => view.root.findByProps({'aria-label':'שמירת המלצת עיבוד'}).props.onChange({target:{checked:true}}));
  props.setup.mockImplementation(path => path === 'apply' ? Promise.reject(new Error('connection lost')) : Promise.resolve({}));
  await click('התמונה נכונה — שמירה והמשך');
  expect(text(view.root)).toContain('connection lost');
  expect(text(view.root)).toContain('התמונה נכונה — שמירה והמשך');
  expect(props.setup).not.toHaveBeenCalledWith('cameras/front%2Fdoor/validate', {});
});
it('does not replace another camera check', async () => {
  props.walkTest.data = { active: true, camera: 'other', results: [] };
  await mount(); await click('המשך לתמונה'); await click('התמונה נכונה — שמירה והמשך');
  expect(view.root.findAllByType('button').find(n => text(n) === 'התחל בדיקת זיהוי').props.disabled).toBe(true);
});
it('skips Frigate geometry approval for a directly connected camera', async () => {
  props.direct = true;
  await mount(); await click('המשך לתמונה'); await click('התמונה נכונה — שמירה והמשך');
  expect(props.setup).not.toHaveBeenCalledWith('cameras/front%2Fdoor/validate', {});
});
it('resumes an active check loaded asynchronously and retains its completed result', async () => {
  await mount();
  props.walkTest.data = { active: true, camera: 'front/door', started_at: 200, results: [] };
  await act(() => view.update(<CameraCheck {...props} />));
  expect(text(view.root)).toContain('עצירת בדיקה');
  props.walkTest.data = { active: false, camera: 'front/door', started_at: 200, results: [{ person: 'Ronen', event_id: 'late' }] };
  await act(() => view.update(<CameraCheck {...props} />));
  expect(text(view.root)).toContain('הבדיקה הצליחה');
  expect(text(view.root)).toContain('Ronen');
});
it('never presents an old session as a successful new check', async () => {
  props.walkTest.data = { active: false, camera: 'front/door', started_at: 50, results: [{ person: 'Old result', event_id: 'old' }] };
  await mount(); await click('המשך לתמונה'); await click('התמונה נכונה — שמירה והמשך'); await click('התחל בדיקת זיהוי');
  expect(text(view.root)).not.toContain('Old result');
  expect(text(view.root)).not.toContain('הבדיקה הצליחה');
});
it('does not report success or allow a replacement check while results are unavailable', async () => {
  props.walkTest.data = { active: true, camera: 'front/door', started_at: 200, results: [{ person: 'Ronen', event_id: 'e' }] };
  await mount();
  props.walkTest = { ...props.walkTest, error: new Error('offline'), data: { ...props.walkTest.data, active: false } };
  await act(() => view.update(<CameraCheck {...props} />));
  expect(text(view.root)).not.toContain('הבדיקה הצליחה');
  expect(text(view.root)).toContain('לא ניתן לקרוא');
  expect(view.root.findAllByType('button').find(n => text(n) === 'התחל בדיקת זיהוי').props.disabled).toBe(true);
});
it('cannot approve camera geometry without a displayed frame', async () => {
  preview.ready = false;
  await mount(); await click('המשך לתמונה');
  expect(view.root.findAllByType('button').find(n => text(n) === 'התמונה נכונה — שמירה והמשך').props.disabled).toBe(true);
  await click('התמונה נכונה — שמירה והמשך');
  expect(props.setup).not.toHaveBeenCalledWith('cameras/front%2Fdoor/validate', {});
});
it('preserves explicit advanced choices instead of applying the earlier automatic recommendation', async () => {
  await mount(); await click('המשך לתמונה');
  await act(() => view.root.findByType('details').props.onToggle({ currentTarget: { open: true } }));
  await act(() => view.root.findByType('details').props.onToggle({ currentTarget: { open: false } }));
  await click('התמונה נכונה — שמירה והמשך');
  expect(props.setup).not.toHaveBeenCalledWith('apply', expect.anything());
  expect(props.setup).toHaveBeenCalledWith('cameras/front%2Fdoor/validate', {});
});
it('cannot stop a replacement session on the same camera from an older check view', async () => {
  props.walkTest.data = { active: true, camera: 'front/door', started_at: 100, results: [] };
  await mount();
  props.walkTest.data = { active: true, camera: 'front/door', started_at: 200, results: [] };
  await act(() => view.update(<CameraCheck {...props} />));
  expect(view.root.findAllByType('button').find(n => text(n) === 'התחל בדיקת זיהוי').props.disabled).toBe(true);
  await click('חזרה למצלמות');
  expect(props.setup).not.toHaveBeenCalledWith('walk-test/stop', expect.anything());
  expect(props.onClose).toHaveBeenCalledOnce();
});

it('shows failed attempts without presenting them as recognition success', async () => {
  props.walkTest.data = { active: true, camera: 'front/door', started_at: 100,
    results: [{ event_id: 'failed', outcome: 'no_face', reason: 'face_too_small' }] };
  await mount();
  expect(text(view.root)).not.toContain('הבדיקה הצליחה');
  expect(text(view.root)).toContain('face_too_small');
});

it('preserves decoder settings unless the recommendation is explicitly selected', async () => {
  await mount(); await click('המשך לתמונה'); await click('התמונה נכונה — שמירה והמשך');
  expect(props.setup).not.toHaveBeenCalledWith('apply', expect.anything());
});

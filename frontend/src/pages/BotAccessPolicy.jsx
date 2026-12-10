import React, { useState } from 'react';
import { api } from '../api.js';
import { useResource } from '../hooks.js';
import { Loading } from '../ui.jsx';

const post = (path, body) => api(path, { method: 'POST', headers: { 'X-FaceID-Setup': '1' }, body: JSON.stringify(body) });

/** These are existing HA accounts. Face recognition never creates a login identity. */
export function BotAccessPolicy() {
  const policy = useResource('access/policy');
  const accounts = useResource('access/users');
  const [enabled, setEnabled] = useState(null);
  const [userId, setUserId] = useState('');
  const [role, setRole] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const run = async work => {
    setBusy(true); setError(''); setMessage('');
    try { await work(); }
    catch (failure) { setError(failure.status === 403 ? 'שינוי הרשאות דורש מנהל Home Assistant.' : 'עדכון ההרשאות לא הושלם. אפשר לרענן ולנסות שוב.'); }
    finally { setBusy(false); }
  };
  if (policy.loading || accounts.loading) return <Loading text="טוען מדיניות וחשבונות…" />;
  if (policy.error || accounts.error || !policy.data || !accounts.data) return <div role="alert" className="bot-form-error"><p>לא ניתן לקרוא את מדיניות ההרשאות וחשבונות Home Assistant.</p><button className="button secondary" onClick={() => { policy.reload(); accounts.reload(); }}>רענון הרשאות</button></div>;
  const checked = enabled ?? policy.data.enabled;
  const user = accounts.data.users.find(item => item.id === userId);
  const temporary = Object.entries(policy.data.temporary_assignments?.[userId] || {});
  const saveRole = nextRole => run(async () => {
    const result = await post('access/assignments', { user_id: userId, role: nextRole });
    policy.setData(result); setRole(nextRole || ''); setMessage('ההרשאה עודכנה');
  });
  return <div className="bot-access-policy">
    <p>הרשאות FaceID חלות על חשבון Home Assistant קיים. הן נפרדות מזיהוי הפנים ומהרשאות הכניסה ב־Access1.</p>
    <label className="bot-enable"><span><b>אכיפת הרשאות בממשק</b><small>{policy.data.enabled ? 'המדיניות נשמרה כפעילה.' : 'האכיפה כבויה. בקשת הרשאה מהבוט אינה הרשאה פעילה.'}</small></span>
      <input type="checkbox" aria-label="אכיפת הרשאות בממשק" checked={Boolean(checked)} disabled={busy} onChange={event => { setEnabled(event.target.checked); setMessage(''); }} /></label>
    <div className="button-row"><button className="button secondary" disabled={busy || enabled === null || enabled === policy.data.enabled} onClick={() => run(async () => {
      const result = await post('access/policy', { enabled: checked }); policy.setData(result); setEnabled(null); setMessage('מדיניות ההרשאות נשמרה');
    })}>שמירת מדיניות הרשאות</button></div>
    <h3>הרשאות של חשבון קיים</h3>
    <div className="bot-access-fields"><label>חשבון Home Assistant<select aria-label="חשבון Home Assistant" value={userId} disabled={busy} onChange={event => {
      setUserId(event.target.value); setRole(policy.data.assignments?.[event.target.value] || ''); setMessage('');
    }}><option value="">בחר חשבון</option>{accounts.data.users.map(item => <option key={item.id} value={item.id}>{item.name}{item.is_admin ? ' · מנהל HA' : ''}</option>)}</select></label>
      {user && !user.is_admin && <label>הרשאה בממשק<select aria-label="הרשאה בממשק" value={role} disabled={busy} onChange={event => { setRole(event.target.value); setMessage(''); }}>
        <option value="">ללא שיוך מפורש</option><option value="viewer">צפייה</option><option value="operator">תפעול</option>
      </select></label>}</div>
    {user?.is_admin && <p className="muted">זהו מנהל Home Assistant. גישת הניהול נשמרת לצורך ניהול ושחזור המערכת.</p>}
    {user && !user.is_admin && <>
      {temporary.length > 0 && <div className="bot-temporary-grants">{temporary.map(([id, grant]) => <p key={id}>
        <b>{grant.valid_until <= Date.now() / 1000 ? 'הרשאת אורח הסתיימה' : grant.valid_from > Date.now() / 1000 ? 'הרשאת אורח מתוזמנת' : 'הרשאת אורח לזמן מוגבל'}</b>
        {' · '}{grant.role === 'operator' ? 'תפעול' : 'צפייה'}<br />
        {new Date(grant.valid_from * 1000).toLocaleString('he-IL')}{' — '}{new Date(grant.valid_until * 1000).toLocaleString('he-IL')}
      </p>)}<p>שינוי השיוך מחליף גם את הרשאות האורח הזמניות של החשבון.</p></div>}
      <p className="muted">שיוך ידני נשמר ללא הגבלת זמן. שינוי או הסרת שיוך אינם משנים את הרשאות הכניסה הפיזית.</p>
      <div className="button-row"><button className="button secondary" disabled={busy || !policy.data.enabled} onClick={() => saveRole(role || null)}>עדכון הרשאה</button>
        {(temporary.length > 0 || policy.data.assignments?.[userId]) && <button className="button secondary" disabled={busy} onClick={() => saveRole(null)}>ביטול כל שיוכי ההרשאות</button>}
      </div>
    </>}
    {error && <p className="bot-form-error" role="alert">{error}</p>}{message && <p role="status">{message}</p>}
  </div>;
}

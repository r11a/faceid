import React, { useEffect, useState } from 'react';
import { ArrowLeft, Check, MessageCircle, RefreshCw, Send, ShieldCheck } from 'lucide-react';
import { api } from '../api.js';
import { useResource } from '../hooks.js';
import { Badge, ErrorState, Loading, PageHeader, dateTime } from '../ui.jsx';
import { BotAccessPolicy } from './BotAccessPolicy.jsx';
import '../bots.css';

const providerNames = { telegram: 'Telegram', whatsapp: 'WhatsApp' };
const statuses = {
  disabled: ['כבוי', 'neutral'], starting: ['מתחיל להאזין', 'info'],
  polling: ['ממתין להודעות', 'info'], waiting_webhook: ['ממתין להודעה ראשונה', 'neutral'],
  receiving: ['התקבלו הודעות', 'success'], error: ['נדרש טיפול בחיבור', 'warning'],
};
const secretFields = {
  telegram: [['bot_token', 'מפתח Telegram']],
  whatsapp: [['access_token', 'אסימון WhatsApp'], ['app_secret', 'App Secret'], ['verify_token', 'Verify Token']],
};
const roleLabels = { viewer: 'צפייה', operator: 'תפעול', admin: 'ניהול' };
const permissionLabels = { applied: 'שיוך נשמר', pending: 'ממתין לאישור', failed: 'השיוך לא הושלם', not_requested: 'לא התבקשה הרשאה' };
const formFrom = (config = {}) => ({ enabled: Boolean(config.enabled),
  allowed_senders: (config.allowed_senders || []).join('\n'),
  phone_number_id: config.phone_number_id || '', api_version: config.api_version || 'v27.0' });

function ProviderForm({ provider, config, onSaved, hidden }) {
  const [form, setForm] = useState(() => formFrom(config));
  const [secrets, setSecrets] = useState({});
  const [clear, setClear] = useState([]);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);
  const configKey = JSON.stringify(config);
  useEffect(() => { if (!dirty) setForm(formFrom(JSON.parse(configKey))); }, [configKey, dirty]);
  const title = providerNames[provider];
  const update = change => { setForm(current => ({ ...current, ...change })); setDirty(true); setSaved(false); };
  const save = async () => {
    setError(''); setSaved(false);
    const senders = [...new Set(form.allowed_senders.split(/[\s,;]+/).filter(Boolean))];
    if (form.enabled && !senders.length) { setError('יש להגדיר לפחות שולח מורשה אחד לפני הפעלת הבוט.'); return; }
    if (senders.some(id => !/^\d+$/.test(id) && !(provider === 'whatsapp' && /^[A-Z]{2}\.[A-Za-z0-9]{1,96}$/.test(id)))) { setError('יש להזין מזהי שולחים תקינים. ב־Telegram נדרש מזהה מספרי; ב־WhatsApp מספר מלא ללא + או מזהה BSUID שהתקבל מ־Meta.'); return; }
    if (provider === 'whatsapp' && form.enabled && !/^\d+$/.test(form.phone_number_id)) { setError('יש להזין מזהה מספר WhatsApp Business תקין.'); return; }
    if (provider === 'whatsapp' && !/^v\d+\.\d+$/.test(form.api_version)) { setError('גרסת API צריכה להיות בפורמט v27.0.'); return; }
    if (form.enabled && secretFields[provider].some(([key]) => clear.includes(key) || (!secrets[key]?.trim() && !config[`${key}_configured`]))) {
      setError('יש להשלים את מפתחות החיבור לפני הפעלת הבוט.'); return;
    }
    const values = { enabled: form.enabled, allowed_senders: senders };
    if (provider === 'whatsapp') Object.assign(values, { phone_number_id: form.phone_number_id.trim(), api_version: form.api_version.trim() });
    for (const [key] of secretFields[provider]) if (secrets[key]?.trim() && !clear.includes(key)) values[key] = secrets[key].trim();
    const body = { [provider]: values };
    if (clear.length) body.clear_secrets = clear.map(key => `${provider}.${key}`);
    setBusy(true);
    try {
      const result = await api('bots/config', { method: 'POST', headers: { 'X-FaceID-Setup': '1' }, body: JSON.stringify(body) });
      setSecrets({}); setClear([]); setDirty(false); setSaved(true);
      setForm(formFrom(result.config[provider])); onSaved(result);
    } catch (failure) {
      setError(failure.status === 403 ? 'השמירה דורשת מנהל Home Assistant. פתח את התוסף מסרגל הצד עם משתמש מנהל.'
        : 'השמירה לא הושלמה. הפרטים נשארו בטופס; בדוק את החיבור ונסה שוב.');
    } finally { setBusy(false); }
  };
  return <section className="bot-provider-form" hidden={hidden} aria-label={`הגדרת ${title}`}>
    <header><h2>{title}</h2><p>{provider === 'telegram'
      ? 'חבר בוט שנוצר ב־BotFather. אין צורך לפרסם כתובת חיצונית.'
      : 'חיבור באמצעות WhatsApp Business Cloud API. נדרשים חשבון עסקי וכתובת HTTPS ציבורית לקבלת הודעות.'}</p></header>
    <label className="bot-enable"><span><b>קבלת רישומים דרך {title}</b><small>רק שולחים שהוגדרו כאן יוכלו להתחיל רישום.</small></span>
      <input type="checkbox" aria-label={`הפעלת ${title}`} checked={form.enabled} disabled={busy} onChange={event => update({ enabled: event.target.checked })} /></label>
    <div className="bot-fields">
      {provider === 'whatsapp' && <label>מזהה המספר העסקי<input aria-label="מזהה מספר WhatsApp" dir="ltr" value={form.phone_number_id} disabled={busy} autoComplete="off" onChange={event => update({ phone_number_id: event.target.value })} /></label>}
      {secretFields[provider].map(([key, label]) => <div className="bot-secret" key={key}><label>{label}
        <input type="password" aria-label={label} dir="ltr" autoComplete="new-password" value={secrets[key] || ''} disabled={busy || clear.includes(key)}
          placeholder={config[`${key}_configured`] ? 'מפתח שמור — השאר ריק לשמירה' : 'הזן מפתח חיבור'}
          onChange={event => { setSecrets(current => ({ ...current, [key]: event.target.value })); setDirty(true); setSaved(false); }} />
        <small>{config[`${key}_configured`] ? 'קיים מפתח שמור. ערכו אינו מוצג.' : 'טרם נשמר מפתח.'}</small></label>
        {config[`${key}_configured`] && <label className="bot-secret-clear"><input type="checkbox" aria-label={`מחיקת ${label}`} checked={clear.includes(key)} disabled={busy || form.enabled}
          onChange={event => { setClear(current => event.target.checked ? [...current, key] : current.filter(item => item !== key)); setDirty(true); setSaved(false); }} />מחיקת המפתח השמור{form.enabled && <small>יש לכבות את החיבור לפני מחיקה.</small>}</label>}
      </div>)}
      <label className="bot-allowlist">שולחים מורשים<textarea aria-label={`שולחים מורשים ב־${title}`} dir="ltr" rows={3} value={form.allowed_senders} disabled={busy}
        onChange={event => update({ allowed_senders: event.target.value })} placeholder={provider === 'telegram' ? '123456789' : '972501234567'} />
        <small>{provider === 'telegram' ? 'מזהה Telegram מספרי לכל אדם מורשה, לא שם משתמש. מזהה אחד בכל שורה.' : 'מספר מלא עם קידומת מדינה וללא +, או מזהה BSUID מ־Meta. שולח אחד בכל שורה.'}</small></label>
      {provider === 'whatsapp' && <details className="bot-advanced"><summary>פרטי API</summary><label>גרסת Graph API<input aria-label="גרסת WhatsApp API" value={form.api_version} dir="ltr" disabled={busy} onChange={event => update({ api_version: event.target.value })} /></label></details>}
    </div>
    {error && <p className="bot-form-error" role="alert">{error}</p>}
    <footer><button type="button" className="button primary" disabled={busy} onClick={save}>{busy ? 'שומר…' : `שמירת ${title}`}</button>
      {saved && <span role="status"><Check />ההגדרות נשמרו</span>}{dirty && !busy && !saved && <small>יש שינויים שטרם נשמרו</small>}</footer>
  </section>;
}

export function BotsPage() {
  const settings = useResource('bots', { poll: 15000 });
  const registrations = useResource('bots/registrations', { poll: 15000, enabled: Boolean(settings.data && settings.error?.status !== 403) });
  const [provider, setProvider] = useState('telegram');
  const [accessOpen, setAccessOpen] = useState(false);
  const [retrying, setRetrying] = useState(null);
  const [retryError, setRetryError] = useState('');
  if (settings.loading || (!settings.data && !settings.error)) return <Loading text="טוען חיבורי הודעות…" />;
  if (settings.error?.status === 403) return <div className="bots-workspace"><h1>נדרש מנהל Home Assistant</h1><p className="muted">פתח את FaceID מסרגל הצד של Home Assistant עם משתמש מנהל כדי להגדיר את הבוטים.</p></div>;
  if (settings.error && !settings.data) return <ErrorState error={settings.error} retry={settings.reload} />;
  const result = settings.data;
  const retryPermissions = async row => {
    setRetrying(row.id); setRetryError('');
    try {
      await api(`bots/registrations/${encodeURIComponent(row.id)}/retry-permissions`, { method: 'POST', headers: { 'X-FaceID-Setup': '1' }, body: '{}' });
      registrations.reload();
    } catch { setRetryError('עדכון ההרשאות לא הושלם. בדוק את החיבור ומדיניות ההרשאות ונסה שוב.'); }
    finally { setRetrying(null); }
  };
  return <section className="bots-workspace">
    <PageHeader title="רישום דרך הודעות" description="תמונת פנים, פרטים והרשאות — בתהליך רישום אחד." actions={<button className="button ghost" onClick={() => { settings.reload(); registrations.reload(); }}><RefreshCw />רענון מצב</button>} />
    {settings.error && <p className="bot-form-error" role="alert">מצב החיבור אינו מעודכן. הפרטים שהקלדת נשמרו בטופס; אפשר לרענן ולנסות שוב.</p>}
    <div className="bots-layout"><aside className="bots-provider-list" aria-label="ערוצי רישום">
      {Object.keys(providerNames).map(key => { const status = !settings.error && statuses[result.status?.[key]?.state] || ['מצב החיבור אינו זמין', 'neutral']; const Icon = key === 'telegram' ? Send : MessageCircle;
        return <button key={key} className={provider === key ? 'active' : ''} aria-label={providerNames[key]} aria-pressed={provider === key} onClick={() => setProvider(key)}><Icon /><span><b>{providerNames[key]}</b><small>{status[0]}</small></span><ArrowLeft /></button>;
      })}
      <div className="bot-flow"><ShieldCheck /><p>השולח המורשה מעביר תמונה, ממלא פרטים ומאשר את הסיכום. תמונה לבדה אינה מעניקה הרשאת כניסה.</p></div>
    </aside><div className="bots-content">
      <div className="bot-connection-status"><Badge tone={(!settings.error && statuses[result.status?.[provider]?.state] || [null, 'neutral'])[1]}>{(!settings.error && statuses[result.status?.[provider]?.state] || ['מצב החיבור אינו זמין'])[0]}</Badge>
        {!settings.error && result.status?.[provider]?.last_received_at && <small>הודעה אחרונה: {dateTime(result.status[provider].last_received_at)}</small>}</div>
      {Object.keys(providerNames).map(key => <ProviderForm key={key} hidden={provider !== key} provider={key} config={result.config[key]} onSaved={settings.setData} />)}
      {provider === 'whatsapp' && <div className="bot-webhook"><b>כתובת קבלת הודעות</b><p>הוסף את הנתיב הבא לכתובת HTTPS הציבורית של FaceID והגדר אותו ב־Meta. כתובת Ingress פנימית של Home Assistant אינה כתובת ציבורית לבוט.</p><code dir="ltr">{result.webhook_path}</code></div>}
    </div></div>
    <details className="bot-access-details" onToggle={event => setAccessOpen(event.currentTarget.open)}><summary>הרשאות גישה לממשק</summary>{accessOpen && <BotAccessPolicy />}</details>
    <section className="bot-history"><header><h2>רישומים אחרונים</h2><span>זהות והרשאות מוצגות בנפרד</span></header>
      {retryError && <p className="bot-form-error" role="alert">{retryError}</p>}
      {registrations.loading ? <Loading text="טוען רישומים…" /> : registrations.error ? <p className="bot-form-error" role="alert">היסטוריית הרישום אינה זמינה. אפשר לרענן ולנסות שוב.</p>
        : !registrations.data?.registrations?.length ? <p className="muted">עדיין אין רישומים דרך הבוטים.</p>
          : <div className="bot-registration-list">{registrations.data.registrations.map(row => {
            const pending = row.state === 'permissions_pending' || row.permissions?.state === 'pending' || ['ui', 'access1'].some(key => row.permissions?.[key]?.state === 'pending');
            const label = pending ? 'ממתין לאישור הרשאות' : row.state === 'completed' ? 'הרישום נשמר' : 'דורש בדיקה';
            return <div key={row.id}><span><b>{row.name}</b><small>{row.kind === 'guest' ? 'אורח' : 'משתמש'} · {providerNames[row.provider] || 'הודעות'} · {dateTime(row.created_at)}</small>
              {row.permissions?.ui && <small>ממשק FaceID · {roleLabels[row.permissions.ui.role] ? `${roleLabels[row.permissions.ui.role]} · ` : ''}{permissionLabels[row.permissions.ui.state] || 'מצב לא זמין'}</small>}
              {row.permissions?.access1 && <small>כניסה Access1 · {permissionLabels[row.permissions.access1.state] || 'מצב לא זמין'}</small>}
            </span><div className="bot-registration-state"><Badge tone={pending || row.state !== 'completed' ? 'warning' : 'neutral'}>{label}</Badge>
              {(pending || ['ui', 'access1'].some(key => row.permissions?.[key]?.state === 'failed')) && <button className="text-button" aria-label={`ניסיון נוסף להרשאות של ${row.name}`} disabled={retrying !== null} onClick={() => retryPermissions(row)}>{retrying === row.id ? 'מעדכן…' : 'ניסיון נוסף להרשאות'}</button>}
            </div></div>;
          })}</div>}
    </section>
  </section>;
}

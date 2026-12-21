import React, { useEffect, useState } from "react";
import { Camera, CheckCircle2, CircleAlert, Plug, RotateCcw } from "lucide-react";
import { api } from "../api.js";
// Setup.jsx imports this module; these helpers are only used at render time.
import { setupApi, useAction } from "./Setup.jsx";
import "../standalone.css";

// Standalone edition only (7.2.2-S5.0, from S2.1/S2.2/S4.1): find cameras and NVR channels on
// the network, check them with one login, add them to the local Frigate or to FaceID only,
// and the live connection test. The add-on never shows these (its server has no such routes).

function Row({ ok, title, text }) {
  return <div className="health-row"><span className={ok ? "good" : "bad"}>{ok ? <CheckCircle2 /> : <CircleAlert />}</span>
    <div><b>{title}</b><small>{text}</small></div></div>;
}

const FRIGATE_REASONS = {
  not_configured: "לא הוגדרה כתובת Frigate",
  unreachable: "Frigate לא עונה בכתובת הזו",
  timeout: "Frigate לא ענה בזמן",
  tls: "אימות תעודת TLS של Frigate נכשל",
  login_required: "Frigate דורש משתמש וסיסמה",
  login_failed: "הכניסה ל־Frigate נכשלה: בדקו משתמש וסיסמה",
  http_error: "Frigate החזיר שגיאה",
};
const age = at => { const s = Math.max(0, Math.round(Date.now() / 1000 - at)); return s < 120 ? `לפני ${s} ש׳` : `לפני ${Math.round(s / 60)} דק׳`; };

/** "Test connection": a live check of Frigate (login, cameras) and the broker (connected, Frigate events seen). */
export function ConnectionTest() {
  const [result, setResult] = useState(null);
  const [busy, run] = useAction();
  const test = () => run(async () => setResult(await api("setup/connections/test")));
  const f = result?.frigate, m = result?.mqtt;
  return <div className="connection-test">
    <button className="button secondary" disabled={busy} onClick={test}><Plug />{busy ? "בודק…" : "בדיקת חיבור"}</button>
    {result && result.applicable === false && <small>מקליט חיצוני: Frigate ו־MQTT אינם בשימוש בשרת הזה.</small>}
    {result && result.applicable !== false && <div className="health-list">
      <Row ok={f.ok && !f.missing_cameras.length} title="Frigate" text={f.ok
        ? `מחובר${f.authenticated ? " ומחובר כמשתמש" : ""} · ${f.cameras.length} מצלמות${f.missing_cameras.length ? ` · חסרות ב־Frigate: ${f.missing_cameras.join(", ")}` : ""}`
        : `${FRIGATE_REASONS[f.reason] || "לא ניתן להתחבר"}${f.http_status ? ` (HTTP ${f.http_status})` : ""}`} />
      <Row ok={m.connected} title="MQTT" text={m.connected ? "מחובר לברוקר" : "אין חיבור לברוקר MQTT"} />
      {m.connected && <Row ok={m.frigate_events > 0} title="אירועי Frigate" text={m.frigate_events > 0
        ? `${m.frigate_events} אירועים התקבלו · האחרון ${age(m.last_frigate_event_at)}`
        : "עדיין לא התקבלו אירועים: עברו מול מצלמה, או בדקו שב־Frigate מוגדר אותו ברוקר"} />}
    </div>}
  </div>;
}

/** External NVR profile: nothing to connect; recordings and FaceID-only channels. */
export function ExternalRecorderNote({ navigate }) {
  return <div className="safety-note"><Camera /><span><b>מקליט חיצוני</b>
    <small>ההקלטות נשמרות במקליט. Frigate ו־MQTT אינם בשימוש בשרת הזה. הוסיפו ערוצים ל־FaceID בחיפוש המצלמות.</small></span>
    {navigate && <button className="button secondary" onClick={() => navigate("settings")}>הגדרות מקליט ואחסון</button>}</div>;
}

const CHECK_REASONS = {
  login_failed: "שם משתמש או סיסמה שגויים",
  no_rtsp: "המכשיר לא מקבל חיבור RTSP (פורט 554)",
  no_known_stream: "לא נמצא זרם וידאו: בדקו שה־ONVIF או ה־RTSP פעילים במצלמה, או הזינו מספר ערוץ",
  no_stream: "לא נמצא זרם וידאו", unreachable: "המצלמה לא עונה", timeout: "המצלמה לא ענתה בזמן",
};
const APPLY_STATES = {
  saving: "שומר ב־Frigate…", restarting: "Frigate מופעל מחדש…", waiting: "ממתין לתמונה מהמצלמות…",
  done: "המצלמות נוספו ל־Frigate", restored: "ההגדרה הקודמת של Frigate שוחזרה",
  cameras_without_frames: "חלק מהמצלמות לא שולחות תמונה", failed: "השחזור נכשל: בדקו את Frigate", rejected: "Frigate דחה את ההגדרה",
};
const APPLY_REASONS = { safe_mode: "Frigate עלה במצב בטוח", frigate_not_answering: "Frigate לא חזר לפעול בזמן", user: "לבקשתכם" };
const running = state => ["saving", "restarting", "waiting"].includes(state);
const streamText = s => s ? `${s.width}×${s.height} ${String(s.codec || "").toUpperCase()}${s.fps ? ` ${s.fps}fps` : ""}` : "—";

/** Find cameras on the network, check them with one login, add them to Frigate or to FaceID only. */
export function SiteCameras({ existing, reload, onAdded, frigateAvailable = true }) {
  const [login, setLogin] = useState({ username: "admin", password: "" });
  const [devices, setDevices] = useState(null);
  const [manual, setManual] = useState({ ip: "", channel: 1 });
  const [checks, setChecks] = useState({});
  const [chosen, setChosen] = useState({});
  const [record, setRecord] = useState({ mode: "continuous", days: 7 });
  const [apply, setApply] = useState(null);
  const [storage, setStorage] = useState(null);
  const [busy, run] = useAction();
  useEffect(() => { if (frigateAvailable) api("setup/site/storage").then(value => setStorage(value.storage)).catch(() => {}); }, [frigateAvailable]);
  const faceidOnly = channel => run(async () => {
    const result = await setupApi("site/native", { candidate: channel.candidate });
    reload(); if (result?.camera) onAdded?.(result.camera);
  }, "המצלמה נוספה ל־FaceID: המקליט ממשיך להקליט, FaceID מתעורר בעצמו");
  useEffect(() => {
    if (!running(apply?.state)) return undefined;
    const timer = setInterval(async () => {
      try { const value = await api("setup/site/apply"); setApply(value); if (!running(value.state)) reload(); } catch { /* next poll */ }
    }, 2000);
    return () => clearInterval(timer);
  }, [apply?.state]);
  const used = () => [...existing, ...Object.values(chosen).map(item => item.name)];
  const suggest = (device, channel) => {
    const base = (channel.label || device.name || device.model || `cam_${device.ip.split(".").pop()}`).replace(/[^A-Za-z0-9_-]+/g, "_").replace(/^[_-]+|[_-]+$/g, "").slice(0, 28) || "camera";
    let name = /^\d/.test(base) ? `cam_${base}` : base, index = 2;
    while (used().some(item => item.toLowerCase() === name.toLowerCase())) name = `${base}_${index++}`;
    return name;
  };
  const search = () => run(async () => setDevices((await api("setup/site/scan")).devices));
  const check = device => run(async () => {
    const result = await setupApi("site/check", { ip: device.ip, onvif_url: device.onvif_url || "", channel: Number(device.channel || 1), ...login });
    setChecks(current => ({ ...current, [device.ip]: { ...result, device } }));
  });
  const toggle = (device, channel) => setChosen(current => {
    const next = { ...current };
    if (next[channel.candidate]) delete next[channel.candidate];
    else next[channel.candidate] = { candidate: channel.candidate, name: suggest(device, channel), door: false };
    return next;
  });
  const edit = (key, values) => setChosen(current => ({ ...current, [key]: { ...current[key], ...values } }));
  const names = Object.values(chosen).map(item => item.name);
  const invalid = names.some((name, index) => !/^[A-Za-z0-9_-]{1,40}$/.test(name) || existing.includes(name) || names.indexOf(name) !== index);
  const start = () => run(async () => setApply(await setupApi("site/apply", { cameras: Object.values(chosen), record_mode: record.mode, record_days: Number(record.days) })));
  const restore = () => run(async () => { setApply(await setupApi("site/restore", {})); reload(); }, "ההגדרה הקודמת של Frigate שוחזרה");
  const list = [...(devices || []), ...Object.values(checks).map(item => item.device).filter(device => !(devices || []).some(d => d.ip === device.ip))];
  return <div className="verify-box site-cameras"><h4>חיפוש מצלמות ברשת</h4>
    <small>FaceID מחפש מצלמות ומקליטים ברשת ובודק אותם עם שם המשתמש והסיסמה. כל ערוץ אפשר להוסיף {frigateAvailable ? "ל־Frigate (Frigate מקליט), או " : ""}ל־FaceID בלבד (המקליט החיצוני מקליט). הסיסמה נשארת בשרת.</small>
    {storage && <small>אחסון הקלטות: {storage.free_gb} GB פנויים מתוך {storage.total_gb} GB</small>}
    <div className="settings-columns">
      <label>משתמש המצלמה<input value={login.username} onChange={e => setLogin({ ...login, username: e.target.value })} dir="ltr" autoComplete="off" /></label>
      <label>סיסמת המצלמה<input type="password" value={login.password} onChange={e => setLogin({ ...login, password: e.target.value })} dir="ltr" autoComplete="new-password" /></label>
    </div>
    <div className="button-row">
      <button className="button secondary" disabled={busy} onClick={search}><Camera />{busy && !devices ? "מחפש…" : "חיפוש מצלמות ברשת"}</button>
      <span className="inline-form"><input value={manual.ip} onChange={e => setManual({ ...manual, ip: e.target.value.trim() })} placeholder="כתובת IP" aria-label="כתובת IP" dir="ltr" />
        <input type="number" min="1" max="64" value={manual.channel} onChange={e => setManual({ ...manual, channel: e.target.value })} title="ערוץ (במקליט)" aria-label="ערוץ" dir="ltr" />
        <button className="button secondary" disabled={busy || !login.password || !/^\d+\.\d+\.\d+\.\d+$/.test(manual.ip)} onClick={() => check({ ip: manual.ip, channel: manual.channel, name: "" })}>בדיקה</button></span>
    </div>
    {devices && !devices.length && <small>לא נמצאו מצלמות. הזינו כתובת IP, או בדקו שהשרת והמצלמות באותה רשת.</small>}
    <div className="health-list">{list.map(device => {
      const result = checks[device.ip];
      return <div key={device.ip} className="site-device">
        <div className="setting-row"><div><b dir="ltr">{device.ip}</b><span>{[device.name, device.hardware, result?.manufacturer, result?.model].filter(Boolean).join(" · ") || "מצלמה"}
          {device.onvif !== undefined && ` · ${device.onvif ? "ONVIF" : "RTSP בלבד"}`}</span></div>
          <button className="button secondary" disabled={busy || !login.password} onClick={() => check(device)}>{result ? "בדיקה חוזרת" : "בדיקה"}</button></div>
        {result && !result.ok && <span className="bad-text">⚠ {CHECK_REASONS[result.reason] || result.reason}</span>}
        {result?.channels?.filter(channel => channel.candidate).map(channel => {
          const pick = chosen[channel.candidate];
          return <div key={channel.candidate} className="site-channel">
            {channel.thumbnail ? <img src={channel.thumbnail} alt="" /> : <div className="site-thumb-empty">אין תמונה</div>}
            <div><b>{result.channels.length > 1 ? `ערוץ ${channel.channel}` : "מצלמה"}{channel.label ? ` · ${channel.label}` : ""}</b>
              <small>ראשי {streamText(channel.streams.main)} · משני {streamText(channel.streams.sub)}</small>
              {frigateAvailable && !channel.streams.sub && <small>⚠ אין זרם משני: Frigate יזהה מהזרם הראשי בהקטנה (עומס גבוה יותר)</small>}
              <div className="button-row">
                {frigateAvailable && <label className="face-check"><input type="checkbox" checked={Boolean(pick)} onChange={() => toggle(device, channel)} /> הוסף ל־Frigate</label>}
                <button className="button secondary" disabled={busy || Boolean(pick)} onClick={() => faceidOnly(channel)}>FaceID בלבד (המקליט מקליט)</button>
              </div>
              {pick && <div className="inline-form">
                <input value={pick.name} onChange={e => edit(channel.candidate, { name: e.target.value })} dir="ltr" aria-label="שם המצלמה" />
                <label className="face-check"><input type="checkbox" checked={pick.door} onChange={e => edit(channel.candidate, { door: e.target.checked })} /> מצלמת דלת (זיהוי פנים)</label></div>}
            </div></div>;
        })}
      </div>;
    })}</div>
    {names.length > 0 && <>
      <div className="settings-columns">
        <label>הקלטה<select value={record.mode} onChange={e => setRecord({ ...record, mode: e.target.value })}><option value="continuous">רציפה</option><option value="motion">בתנועה בלבד</option></select></label>
        <label>ימים לשמירה<input type="number" min="1" max="365" value={record.days} onChange={e => setRecord({ ...record, days: e.target.value })} dir="ltr" /></label>
      </div>
      {invalid && <small className="bad-text">שם מצלמה: אותיות באנגלית, ספרות, _ או -, בלי כפילויות</small>}
      {Object.values(chosen).some(item => item.door) ? null : <small>⚠ לא סומנה מצלמת דלת: המצלמות יוקלטו בלבד, בלי זיהוי פנים</small>}
      <button className="button primary" disabled={busy || invalid || running(apply?.state)} onClick={start}>הוספת {names.length} מצלמות ל־Frigate</button>
    </>}
    {apply && apply.state !== "idle" && <div className="health-list">
      <Row ok={["done"].includes(apply.state)} title={APPLY_STATES[apply.state] || apply.state}
        text={apply.message ? (APPLY_REASONS[apply.message] || apply.message) : running(apply.state) ? "זה יכול לקחת עד שתי דקות" : ""} />
      {Object.entries(apply.cameras || {}).map(([name, value]) => <Row key={name} ok={value === "ok"} title={name}
        text={value === "ok" ? `תמונה מתקבלת${(apply.doors || []).includes(name) ? " · זיהוי פנים פעיל" : " · הקלטה בלבד"}` : value === "pending" ? "ממתין…" : "אין תמונה מהמצלמה"} />)}
      {["done", "cameras_without_frames"].includes(apply.state) && <button className="button danger-ghost" disabled={busy} onClick={restore}><RotateCcw />שחזור ההגדרה הקודמת של Frigate</button>}
    </div>}
  </div>;
}

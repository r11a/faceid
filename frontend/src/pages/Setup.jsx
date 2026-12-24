import React, { useEffect, useState } from "react";
import { Camera, CheckCircle2, CircleAlert, DoorOpen, Play, Plug, RotateCcw, ScanFace, Square, Users } from "lucide-react";
import { api } from "../api.js";
import { useResource } from "../hooks.js";
import { IntercomPage, LiveFrame } from "./Security.jsx";
import { ReadinessLines, VIEW_RESULTS } from "./setupChecks.jsx";
import { CameraCheck } from "./CameraCheck.jsx";
import { ConnectionTest, ExternalRecorderNote, SiteCameras } from "./SiteCameras.jsx";
import { Badge, ErrorState, Loading, PageHeader, Panel, percent, useToast } from "../ui.jsx";

// 6.9.1 guided setup. Every setup call is admin-only on the server; writes carry the setup confirm header.
export const setupApi = (path, body) => api(`setup/${path}`, body === undefined ? {} : {
  method: "POST", headers: { "Content-Type": "application/json", "X-FaceID-Setup": "1" }, body: JSON.stringify(body),
});

const CAMERA_WARNINGS = {
  no_restream: "אין Restream ב־Frigate: זיהוי מהיר בזרם לא יהיה זמין במצלמה זו",
  camera_disabled: "המצלמה כבויה ב־Frigate",
  snapshots_disabled: "Snapshots כבויים ב־Frigate",
  person_not_tracked: "Frigate לא עוקב אחרי person במצלמה זו",
};
const NOTES = {
  low_resolution: "רזולוציה נמוכה: הפנים צריכות להיות קרובות. עדיף הזרם הראשי של המצלמה",
  cpu_codec: "הקידוד אינו נתמך בפענוח GPU: הפענוח יתבצע במעבד",
  no_gpu: "לא נמצא GPU: הפענוח יתבצע במעבד",
};
const CAMERA_STATUS = {
  validated: ["מאושרת", "success"], pending: ["ממתינה לבדיקה הראשונה", "info"],
  changed: ["השתנתה: נדרש אישור", "warning"], unvalidated: ["טרם אושרה", "warning"],
};

function Row({ ok, title, text }) {
  return <div className="health-row"><span className={ok ? "good" : "bad"}>{ok ? <CheckCircle2 /> : <CircleAlert />}</span>
    <div><b>{title}</b><small>{text}</small></div></div>;
}

export function useAction() {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const run = async (work, done) => {
    setBusy(true);
    try { const result = await work(); if (done) toast(done); return result; }
    catch (error) { toast(error.message || "הפעולה נכשלה", "error"); return null; }
    finally { setBusy(false); }
  };
  return [busy, run];
}

function RestartNotice({ show }) {
  const [busy, run] = useAction();
  if (!show) return null;
  return <div className="safety-note"><RotateCcw /><span><b>נדרשת הפעלה מחדש</b><small>השינוי ייכנס לתוקף אחרי הפעלה מחדש של FaceID.</small></span>
    <button className="button primary" disabled={busy} onClick={() => run(() => setupApi("restart", {}), "FaceID מופעל מחדש…")}>הפעל מחדש עכשיו</button></div>;
}

export function ConnectStep({ discovery, reload }) {
  const [form, setForm] = useState({ url: discovery.frigate.url || "", username: "", password: "", verify_tls: discovery.frigate.verify_tls,
    host: discovery.mqtt.host || "", port: discovery.mqtt.port || 1883, user: "", mqtt_password: "" });
  const [restart, setRestart] = useState(false);
  const [busy, run] = useAction();
  const set = key => event => setForm({ ...form, [key]: event.target.type === "checkbox" ? event.target.checked : event.target.value });
  const save = () => run(async () => {
    const frigate = { url: form.url.trim(), verify_tls: form.verify_tls };
    if (form.username) frigate.username = form.username;
    if (form.password) frigate.password = form.password;
    const mqtt = { host: form.host.trim(), port: Number(form.port) };
    if (form.user) mqtt.user = form.user;
    if (form.mqtt_password) mqtt.password = form.mqtt_password;
    const result = await setupApi("apply", { connection: { frigate, mqtt } });
    setRestart(Boolean(result?.restart_required)); reload();
  }, "החיבור נשמר");
  const f = discovery.frigate, m = discovery.mqtt, s = discovery.system;
  return <Panel>
    <div className="health-list">
      <Row ok={f.reachable} title="Frigate (אופציונלי)" text={f.reachable ? `מחובר: ${f.url} · ${f.cameras.length} מצלמות` : f.configured ? `לא ניתן לקרוא את Frigate בכתובת ${f.url}` : "לא הוגדרה כתובת"} />
      <Row ok={m.configured} title="MQTT" text={m.configured ? `ברוקר: ${m.host}:${m.port}` : "אופציונלי · מצלמות ישירות פועלות ללא MQTT"} />
      <Row ok={s.gpu_device} title="מאיץ גרפי" text={s.gpu_device ? `GPU זמין · מנוע ${s.backend || "—"}` : `אין GPU: זיהוי ופענוח במעבד · מנוע ${s.backend || "—"}`} />
      {f.reachable && !f.topic_prefix_matches && <Row ok={false} title="קידומת MQTT של Frigate" text={`Frigate משתמש ב־${f.topic_prefix}; עדכנו את frigate_topic_prefix בהגדרות התוסף`} />}
    </div>
    <details open={!f.reachable || !m.configured}><summary>שינוי חיבור</summary>
      <div className="settings-columns">
        <label>כתובת Frigate<input value={form.url} onChange={set("url")} placeholder="http://ccab4aaf-frigate:5000" dir="ltr" /></label>
        <label>משתמש Frigate<input value={form.username} onChange={set("username")} placeholder={f.username_set ? "ללא שינוי" : "אופציונלי"} dir="ltr" /></label>
        <label>סיסמת Frigate<input type="password" value={form.password} onChange={set("password")} placeholder={f.password_set ? "ללא שינוי" : "אופציונלי"} dir="ltr" /></label>
        <label className="face-check"><input type="checkbox" checked={form.verify_tls} onChange={set("verify_tls")} /> אימות תעודת TLS</label>
        <label>ברוקר MQTT<input value={form.host} onChange={set("host")} placeholder="core-mosquitto" dir="ltr" /></label>
        <label>פורט<input type="number" value={form.port} onChange={set("port")} dir="ltr" /></label>
        <label>משתמש MQTT<input value={form.user} onChange={set("user")} placeholder={m.user_set ? "ללא שינוי" : "אופציונלי"} dir="ltr" /></label>
        <label>סיסמת MQTT<input type="password" value={form.mqtt_password} onChange={set("mqtt_password")} placeholder={m.password_set ? "ללא שינוי" : "אופציונלי"} dir="ltr" /></label>
      </div>
      <button className="button primary" disabled={busy} onClick={save}>שמירת חיבור</button>
    </details>
    <RestartNotice show={restart} />
  </Panel>;
}

export function FrigateSetupCard({ item, onApplied }) {
  const [trust, setTrust] = useState(false);
  const [view, setView] = useState(false);
  const [result, setResult] = useState(null);
  const [busy, run] = useAction();
  useEffect(() => { setTrust(false); setView(false); setResult(null); }, [item?.camera]);
  if (!item) return null;
  const proposal = item.proposal;
  const hard = item.blockers.some(code => ["camera_disabled", "person_not_tracked", "no_restream"].includes(code));
  const apply = () => run(async () => {
    const value = await setupApi(`cameras/${encodeURIComponent(item.camera)}/use-frigate`, { trust: true, view_confirmed: view });
    setResult(value); onApplied?.();
  }, "הגדרות Frigate הוחלו");
  return <div className="verify-box"><h4>מוכנות לזיהוי</h4>
    <ReadinessLines item={item} />
    {proposal && <>
      <h4>שימוש בהגדרות של Frigate</h4>
      <small>FaceID יגדיר במצלמה זו: מקור Restream <b dir="ltr">{proposal.restream}</b> (הזרם ש־Frigate מציג) ואמון ברשת המקומית{proposal.approve_view ? ", ואישור התמונה אם סימנתם שהיא נכונה" : ""}.</small>
      <label className="face-check"><input type="checkbox" checked={trust} disabled={busy} aria-label="אמון ברשת המקומית" onChange={event => setTrust(event.target.checked)} />
        <span><b>אמון ברשת המקומית</b><small>FaceID יקרא את הווידאו מ־Frigate ברשת המקומית, ללא הצפנה. סמנו רק אם הרשת בין FaceID ל־Frigate פרטית.</small></span></label>
      {proposal.approve_view && <label className="face-check"><input type="checkbox" checked={view} disabled={busy} aria-label="התמונה נכונה" onChange={event => setView(event.target.checked)} />
        <span><b>התמונה מראה את אזור הכניסה כרגיל</b><small>מאשר את המצלמה (התאמה מהירה לתיבת האדם של Frigate) כשצורת הזרם תואמת לגודל הזיהוי.</small></span></label>}
      {hard && <small>תקנו קודם את הבעיה ב־Frigate (למעלה).</small>}
      <button className="button primary" disabled={busy || !trust || hard} onClick={apply}>השתמש בהגדרות של Frigate</button>
    </>}
    {result?.view && <small>{VIEW_RESULTS[result.view] || result.view}</small>}
  </div>;
}

const TRIGGER_STATES = {
  same_person_at_door: "האדם כבר זוהה · ממתין לעזיבה", others_at_door: "אנשים נוספים באזור הדלת", connecting: "מתחבר לזרם", no_face: "פעיל · אין פנים", face: "פעיל · פנים באזור הדלת", two_faces: "פעיל · יותר מאדם אחד",
  unavailable: "אין תמונה מהזרם", faces: "פעיל · כמה אנשים באזור הדלת, כל אחד בנפרד", capacity: "אין מקום לזרם נוסף", error: "תקלה: מנסה שוב",
};
const WAKEUPS = [["frigate", "Frigate מעיר"], ["native", "FaceID מעיר"], ["shadow1", "מדידת צל לשעה"], ["shadow24", "מדידת צל ל־24 שעות"]];

// 6.10.0: what wakes FaceID on each camera, and cameras FaceID reads directly (not in Frigate).
export function FaceIdCameras({ frigateCameras, reload, selectedCamera }) {
  const native = useResource("setup/native", { poll: 5000 });
  const [busy, run] = useAction();
  const [form, setForm] = useState({ name: "", url: "" });
  if (!native.data) return null;
  const { direct_cameras: allDirect, triggers, wakeup: wakeups = {} } = native.data;
  const direct = selectedCamera ? allDirect.filter(camera => camera === selectedCamera) : allDirect;
  const wakeup = (camera, value) => run(async () => {
    await setupApi(`cameras/${encodeURIComponent(camera)}/wakeup`, value.startsWith("shadow")
      ? { event_source: "frigate", native_shadow: true, shadow_hours: value === "shadow24" ? 24 : 1 } : { event_source: value, native_shadow: false });
    native.reload(); reload();
  }, "ההתעוררות עודכנה");
  const delayControl = camera => {
    const seconds = wakeups[camera]?.rewake_seconds || 0;
    const options = [...new Set([0, 1, 2, 5, 10, 15, 30, seconds])].sort((a, b) => a - b);
    return <label>המתנה אחרי זיהוי
      <select value={seconds} disabled={busy} aria-label={`המתנה אחרי זיהוי ב־${camera}`} onChange={event => {
        const rewake_seconds = Number(event.target.value);
        run(async () => {
          await setupApi(`cameras/${encodeURIComponent(camera)}/wakeup`, { rewake_seconds });
          native.reload();
        }, "זמן ההמתנה עודכן");
      }}>{options.map(value => <option key={value} value={value}>{value ? `${value} שניות` : "ללא המתנה"}</option>)}</select>
    </label>;
  };
  const add = () => run(async () => {
    await setupApi("native", { name: form.name.trim(), url: form.url.trim() });
    setForm({ name: "", url: "" }); native.reload(); reload();
  }, "המצלמה נוספה ל־FaceID");
  const remove = camera => run(async () => {
    await api(`setup/native/${encodeURIComponent(camera)}`, { method: "DELETE", headers: { "X-FaceID-Setup": "1" } });
    native.reload(); reload();
  }, "המצלמה הוסרה מ־FaceID");
  const state = camera => triggers[camera] ? `${TRIGGER_STATES[triggers[camera].state] || triggers[camera].state}${triggers[camera].detect_ms ? ` · ${triggers[camera].detect_ms} ms לפריים` : ""}` : "לא פעיל";
  const used = frigateCameras.filter(camera => camera.used_by_faceid && !direct.includes(camera.camera) && (!selectedCamera || selectedCamera === camera.camera));
  return <div className="verify-box"><h4>מה מעיר את FaceID</h4>
    <small>FaceID מעיר: גלאי הפנים של FaceID מסתכל על הזרם כמה פעמים בשנייה ומתחיל זיהוי נפרד לכל אדם באזור הדלת. צל: Frigate ממשיך להעיר, ו־FaceID רק רושם בהקלטת הזיהוי מתי היה מתעורר (להשוואה). דורש מקור זרם (Restream או RTSP ישיר) ואמון ברשת המקומית.</small>
    <small>אפשר להגדיר עד {native.data.max_cameras} מצלמות במצבי FaceID וצל יחד. במצב FaceID הזרם נשאר פתוח. המתנה אחרי זיהוי חלה על כל מי שמגיע למצלמה, וברירת המחדל היא ללא המתנה.</small>
    <div className="health-list">
      {used.map(camera => {
        const current = wakeups[camera.camera] || {};
        const value = current.event_source === "native" ? "native" : current.native_shadow ? (current.native_shadow_hours === 24 ? "shadow24" : "shadow1") : "frigate";
        return <div className="setting-row" key={camera.camera}>
          <div><b dir="ltr">{camera.camera}</b><span>Frigate מקליט{value !== "frigate" ? ` · ${state(camera.camera)}${current.native_shadow_until && current.native_shadow ? ` · צל עד ${new Date(current.native_shadow_until * 1000).toLocaleTimeString("he-IL")}` : ""}` : ""}</span></div>
          <select value={value} disabled={busy} aria-label={`התעוררות ב־${camera.camera}`} onChange={event => wakeup(camera.camera, event.target.value)}>
            {WAKEUPS.map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select>
          {value === "native" && delayControl(camera.camera)}</div>;
      })}
      {direct.map(camera => <div className="setting-row" key={camera}>
        <div><b dir="ltr">{camera}</b><span>FaceID בלבד (RTSP ישיר, לא ב־Frigate) · {state(camera)}</span></div>
        {delayControl(camera)}
        <button className="button danger-ghost" disabled={busy} onClick={() => remove(camera)}>הסרה</button></div>)}
    </div>
    {!selectedCamera && <><h4>הוספת מצלמה ל־FaceID בלבד</h4>
    <small>מצלמה או ערוץ NVR שאינם ב־Frigate: FaceID קורא את הזרם הראשי ומתעורר בעצמו. כתובת RTSP פרטית (פורט 554 או 8554). הכתובת נשמרת ב־FaceID ואינה מוצגת שוב.</small>
    <div className="button-row">
      <input dir="ltr" placeholder="שם המצלמה" aria-label="שם המצלמה" value={form.name} disabled={busy} onChange={event => setForm({ ...form, name: event.target.value })} />
      <input dir="ltr" type="password" autoComplete="off" placeholder="rtsp://user:pass@192.168.1.20:554/..." aria-label="כתובת RTSP" value={form.url} disabled={busy} onChange={event => setForm({ ...form, url: event.target.value })} />
      <button className="button primary" disabled={busy || !form.name.trim() || !form.url.trim()} onClick={add}>הוספה</button>
    </div></>}
  </div>;
}

function Recommendation({ camera, facts, stream, onApplied }) {
  const [busy, run] = useAction();
  // 6.9.9: full width keeps the stream's own width (bigger faces, more decode work).
  const [fullWidth, setFullWidth] = useState(false);
  const rec = facts.recommendation;
  const width = fullWidth ? 0 : rec.decode_width;
  // 6.9.8: a different restream (e.g. the substream) is saved together with its decode.
  const streams = stream?.changed ? { streams: { [camera]: stream.isDefault ? null : stream.alias } } : {};
  const apply = decode => run(async () => {
    const result = await setupApi("apply", { cameras: { [camera]: decode }, ...streams }); onApplied({ ...result, streamChanged: Boolean(stream?.changed) });
  }, decode ? "הגדרת הפענוח נשמרה" : "המצלמה תשתמש בהגדרות הכלליות");
  return <div className="verify-box">
    <h4>זרם: {facts.codec?.toUpperCase()} · {facts.width}×{facts.height}{facts.fps ? ` · ${facts.fps} fps` : ""}</h4>
    <span>המלצה: פענוח {rec.gpu_decode ? "GPU" : "מעבד"} · {width ? `${width} px` : "רוחב מקורי"} · כל פריים {rec.decode_step}{rec.delivered_fps ? ` (כ־${rec.delivered_fps} פריימים בשנייה)` : ""}</span>
    {rec.notes.map(note => <small key={note}>⚠ {NOTES[note] || note}</small>)}
    {rec.decode_width > 0 && facts.width > rec.decode_width && <label className="face-check"><input type="checkbox" checked={fullWidth} onChange={event => setFullWidth(event.target.checked)} />
      <span><b>רוחב מלא ({facts.width} px)</b><small>פנים גדולות ב־{Math.round((facts.width / rec.decode_width - 1) * 100)}% ולכן מזוהות ממרחק גדול יותר, תמורת יותר עבודת פענוח. בדקו את העומס בדף המשאבים.</small></span></label>}
    <div className="button-row">
      <button className="button primary" disabled={busy} onClick={() => apply({ gpu_decode: rec.gpu_decode, decode_width: width, decode_step: rec.decode_step })}>שמור המלצה</button>
      <button className="button secondary" disabled={busy} onClick={() => apply(null)}>השתמש בהגדרות הכלליות</button>
    </div>
  </div>;
}

export function ViewStep({ discovery, status, reload, reloadStatus, selectedCamera }) {
  // 6.10.1: cameras added to FaceID only are checked here too (picture and face size, no approval).
  const native = useResource("setup/native");
  const direct = native.data?.direct_cameras || [];
  const frigateUsed = discovery.frigate.cameras.filter(camera => camera.used_by_faceid).map(camera => camera.camera);
  const used = [...frigateUsed, ...direct.filter(name => !frigateUsed.includes(name))];
  const [camera, setCamera] = useState(selectedCamera || used[0] || "");
  useEffect(() => { if (!camera && used.length) setCamera(used[0]); }, [camera, used.length]);
  const [facts, setFacts] = useState(null);
  const [manual, setManual] = useState({ width: "", fps: "", codec: "h264" });
  const [applied, setApplied] = useState(null);
  const [frameReady, setFrameReady] = useState(false);
  const [busy, run] = useAction();
  const info = discovery.frigate.cameras.find(item => item.camera === camera) || {};
  const choices = info.streams || [];
  const [alias, setAlias] = useState(info.restream || "");
  // 6.9.9: a reload after saving (new restream) keeps the "approve again" message; a camera change clears it.
  useEffect(() => { setFacts(null); setApplied(null); }, [camera]);
  useEffect(() => { setAlias(info.restream || ""); }, [camera, info.restream]);
  if (!used.length) return <Panel><p>אין מצלמות פעילות. בחרו מצלמה בשלב הקודם.</p></Panel>;
  const selector = badge => <div className="intercom-selector">{!selectedCamera && <label>מצלמה<select value={camera} onChange={event => setCamera(event.target.value)}>{used.map(name => <option key={name}>{name}</option>)}</select></label>}
    {badge}</div>;
  if (direct.includes(camera)) return <Panel>
    {selector(<Badge tone="success">FaceID בלבד · אין צורך באישור</Badge>)}
    <LiveFrame camera={camera} controls />
    <p className="workspace-info-line"><b>מצלמת FaceID בלבד: אין צורך באישור תמונה.</b> גלאי הפנים של FaceID מסמן את הפנים באותה תמונה שבה מתבצע הזיהוי, ואין תיבה של Frigate להתאים אליה.</p>
    <p className="workspace-info-line">עמדו במקום שבו מזהים אנשים בדרך כלל ולחצו "מדידת פנים". פנים מתחת לסף מסומנות באדום. הזיהוי מהיר כשהפנים מופנות אל המצלמה: אם אנשים עומדים בצד, הוסיפו תמונות ייחוס מהמצלמה הזו או כוונו אותה.</p>
  </Panel>;
  const current = status.cameras.find(item => item.camera === camera);
  const [label, tone] = CAMERA_STATUS[current?.status] || ["לא נבדקה עדיין", "neutral"];
  const stream = { alias, changed: Boolean(alias) && alias !== info.restream, isDefault: alias === info.default_restream };
  const probe = () => run(async () => setFacts(await setupApi(`cameras/${encodeURIComponent(camera)}/probe`, stream.changed ? { alias } : {})));
  const chooseStream = value => { setAlias(value); setFacts(null); setApplied(null); };
  const recommendManual = () => run(async () => setFacts({ ...manual, width: Number(manual.width), fps: Number(manual.fps) || null,
    recommendation: await setupApi("recommend", { width: Number(manual.width), fps: Number(manual.fps) || null, codec: manual.codec }) }));
  const validate = () => run(async () => { if (!frameReady || stream.changed) return; await setupApi(`cameras/${encodeURIComponent(camera)}/validate`, {}); reloadStatus(); }, "התצוגה אושרה");
  return <Panel>
    {selector(<Badge tone={tone}>{label}</Badge>)}
    <LiveFrame camera={camera} controls refreshKey={`${info.restream}-${applied ? 'saved' : 'current'}`} onFrameState={setFrameReady} />
    <p className="workspace-info-line"><b>מדידה בלבד: הזיהוי הרגיל ממשיך לפעול.</b> בדיקת הזיהוי בתהליך ההגדרה משהה בקשות ל־Access1 ממצלמה זו.</p>
    <p className="workspace-info-line">עמדו במקום שבו מזהים אנשים בדרך כלל ולחצו "מדידת פנים". פנים מתחת לסף מסומנות באדום: קרבו את המצלמה או את נקודת העמידה.</p>
    {current?.changes?.length > 0 && <div className="safety-note"><CircleAlert /><span><b>{current.changes.map(item => item.text).join(" · ")}</b><small>{current.message}</small></span></div>}
    {current?.status === "unvalidated" && <p className="workspace-info-line">{current.message}</p>}
    {choices.length > 1 && <div className="verify-box"><h4>זרם הווידאו של FaceID</h4>
      <label>Restream מ־Frigate<select value={alias} onChange={event => chooseStream(event.target.value)} aria-label="בחירת זרם">
        {choices.map(item => <option key={item.alias} value={item.alias}>{item.label === item.alias ? item.alias : `${item.label} · ${item.alias}`}{item.alias === info.default_restream ? " (ברירת מחדל)" : ""}{item.alias === info.restream ? " · בשימוש" : ""}</option>)}</select></label>
      <small>בחרו זרם ולחצו "בדיקת הזרם". הבחירה נשמרת יחד עם המלצת הפענוח. בזרם משנה הפנים קטנות יותר: מדדו פנים אחרי ההחלפה. החלפת זרם מחייבת לאשר את המצלמה שוב.</small></div>}
    {choices.length <= 1 && <p className="workspace-info-line">ב־Frigate יש זרם אחד בלבד למצלמה זו. כדי לבחור זרם משנה, הוסיפו אותו ל־go2rtc של Frigate (למשל {camera}_sub) ופתחו את האשף מחדש.</p>}
    <div className="button-row">
      <button className="button secondary" disabled={busy} onClick={probe}>בדיקת הזרם</button>
      <button className="button primary" disabled={busy || !frameReady || stream.changed} onClick={validate}>התמונה נכונה: אשר מצלמה</button>
    </div>
    {facts?.ok === false && <div className="verify-box"><h4>לא ניתן לבדוק את הזרם ({facts.reason}). הזינו את נתוני המצלמה:</h4>
      <div className="settings-columns">
        <label>רוחב (px)<input type="number" value={manual.width} onChange={event => setManual({ ...manual, width: event.target.value })} dir="ltr" /></label>
        <label>פריימים בשנייה<input type="number" value={manual.fps} onChange={event => setManual({ ...manual, fps: event.target.value })} dir="ltr" /></label>
        <label>קידוד<select value={manual.codec} onChange={event => setManual({ ...manual, codec: event.target.value })}><option value="h264">H.264</option><option value="hevc">H.265</option><option value="mjpeg">MJPEG</option></select></label>
      </div>
      <button className="button secondary" disabled={busy || !Number(manual.width)} onClick={recommendManual}>קבל המלצה</button></div>}
    {facts?.box_matching === false && <div className="safety-note" role="alert"><CircleAlert /><span><b>צורת הזרם ({facts.width}×{facts.height}) שונה מגודל הזיהוי של Frigate ({facts.detect?.width}×{facts.detect?.height})</b>
      <small>במצלמה זו לא תפעל התאמה לתיבת האדם של Frigate: פנים יקושרו לאירוע רק לפי התאמה לתמונה שמורה, והזיהוי עלול להיות איטי יותר או להיכשל. עדיף זרם באותו יחס רוחב־גובה כמו הזיהוי של Frigate.</small></span></div>}
    {facts?.recommendation && <Recommendation key={`${camera}-${facts.width}`} camera={camera} facts={facts} stream={stream} onApplied={result => { setApplied(result); if (result?.streamChanged) { reload?.(); reloadStatus?.(); } }} />}
    {applied && <p className="workspace-info-line">נשמר. ההגדרה תיכנס לתוקף כשזרם המצלמה ייפתח מחדש (אחרי החזקה חמה או הפעלה מחדש).{applied.streamChanged ? " הזרם הוחלף: מדדו פנים ואשרו את המצלמה שוב." : ""}</p>}
    <p className="workspace-info-line">אשרו את המצלמה כשהתמונה מראה את אזור הכניסה כרגיל. אישור מפעיל התאמה מהירה לתיבת האדם של Frigate.</p>
  </Panel>;
}

const IMPORT_WARNINGS = { local_only_kept: "המצלמה נשארה בזיהוי מקומי בלבד. אפשר לשנות זאת בהגדרות המצלמה", direct_rtsp_address_needed: "מקור RTSP ישיר דורש כתובת באתר הזה: נשאר המקור הנוכחי" };

// 6.9.3: one secret-free file to copy this setup to another installation.
export function SiteTransfer({ reloadStatus }) {
  const [site, setSite] = useState(null);
  const [preview, setPreview] = useState(null);
  const [done, setDone] = useState(null);
  const [busy, run] = useAction();
  const download = () => run(async () => {
    const data = await api("setup/export");
    const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 1)], { type: "application/json" }));
    const link = Object.assign(document.createElement("a"), { href: url, download: `faceid-site-${new Date().toISOString().slice(0, 10)}.json` });
    link.click(); URL.revokeObjectURL(url);
  }, "קובץ ההגדרות הורד");
  const choose = file => run(async () => {
    setPreview(null); setDone(null);
    const value = JSON.parse(await file.text());
    setSite(value);
    setPreview(await setupApi("import", { site: value, apply: false }));
  });
  const apply = () => run(async () => {
    const result = await setupApi("import", { site, apply: true });
    setDone(result); setPreview(null); reloadStatus();
  }, "ההגדרות יובאו");
  const settings = Object.entries(preview?.settings || {});
  const cameras = Object.entries(preview?.cameras || {});
  return <div className="verify-box"><h4>העברת הגדרות לאתר אחר</h4>
    <small>הקובץ כולל הגדרות ומצלמות בלבד: ללא סיסמאות, ללא חיבור Frigate/MQTT, ללא כתובות RTSP וללא אנשים (לגלריה יש גיבוי נפרד).</small>
    <div className="button-row">
      <button className="button secondary" disabled={busy} onClick={download}>ייצוא קובץ הגדרות</button>
      <label className="button secondary">ייבוא קובץ הגדרות<input hidden type="file" accept=".json,application/json" onChange={event => event.target.files?.[0] && choose(event.target.files[0])} /></label>
    </div>
    {preview && <div className="evidence-list">
      {!preview.changes && <small>אין שינויים: ההגדרות כבר זהות.</small>}
      {settings.map(([key, change]) => <small key={key}>{key}: {String(change.from ?? "—")} ← {String(change.to)}</small>)}
      {cameras.map(([name, keys]) => <small key={name}>{name}: {keys.includes("new") ? "מצלמה חדשה" : keys.join(", ")}</small>)}
      {preview.skipped.length > 0 && <small>⚠ לא נמצאו ב־Frigate ולא יובאו: {preview.skipped.join(", ")}</small>}
      {preview.warnings.map(item => <small key={item.camera}>⚠ {item.camera}: {IMPORT_WARNINGS[item.reason] || item.reason}</small>)}
      {preview.changes && <button className="button primary" disabled={busy} onClick={apply}>החל את השינויים</button>}
    </div>}
    {done && <div className="evidence-list"><small>יובא: {done.applied.join(", ") || "ללא שינוי"}. מצלמה חדשה, או מצלמה שמקור התמונה שלה השתנה, צריכה אישור תמונה בהגדרה ובדיקה של המצלמה.</small>
      {done.restart_required && <button className="button secondary" disabled={busy} onClick={() => run(async () => { await setupApi("restart", {}); }, "FaceID מופעל מחדש")}>הפעל מחדש את FaceID</button>}</div>}
  </div>;
}

export function SetupPage({ navigate, session }) {
  const status = useResource("setup/status");
  const discovery = useResource("setup/discover");
  const native = useResource("setup/native");
  const studio = useResource("cameras/studio?days=7");
  const readiness = useResource("setup/readiness", { poll: 5000 });
  const [trustFrigate, setTrustFrigate] = useState(false);
  const [acknowledge, setAcknowledge] = useState(false);
  const [backup, setBackup] = useState(true);
  const walkTest = useResource("setup/walk-test", { poll: 2000 });
  const [busy, run] = useAction();
  const query = new URLSearchParams((globalThis.location?.hash || "").split("?")[1] || "");
  const requested = query.get("camera");
  const [selected, setSelected] = useState(requested);
  const [serviceOpen, setServiceOpen] = useState(false);
  // Standalone: the network camera search (open by default while no camera exists yet).
  const [searching, setSearching] = useState(null);
  useEffect(() => setSelected(requested), [requested]);
  if (status.loading || discovery.loading || native.loading || studio.loading) return <Loading text="בודק חיבורים ומצלמות…" />;
  const error = status.error || discovery.error || native.error || studio.error;
  if (error?.status === 403) return <Panel>{session?.data?.edition === "standalone"
    ? <Row ok={false} title="נדרש מנהל מערכת של Access1" text="פתחו את FaceID מתפריט Access1 עם משתמש מנהל מערכת." />
    : <Row ok={false} title="נדרש מנהל Home Assistant" text="פתחו את FaceID מסרגל הצד של Home Assistant עם משתמש מנהל." />}</Panel>;
  if (error) return <ErrorState error={error} retry={() => { status.reload(); discovery.reload(); native.reload(); studio.reload(); }} />;
  const reload = () => { discovery.reload(); status.reload(); studio.reload(); native.reload(); };
  const direct = native.data?.direct_cameras || [];
  const cameras = [...new Set([...(discovery.data?.frigate?.cameras || []).map(item => item.camera), ...direct])];
  const system = discovery.data?.system || {};
  const standalone = system.edition === "standalone";
  const external = standalone && system.recorder === "external";
  const searchOpen = standalone && (searching ?? !cameras.length);
  const startCamera = name => { setSelected(name); navigate?.(`setup?camera=${encodeURIComponent(name)}`); };
  const close = () => { setSelected(null); navigate?.("live"); };
  const walk = walkTest.data;
  if (selected && cameras.includes(selected)) return <CameraCheck key={selected} camera={selected}
    profile={studio.data?.cameras?.find(item => item.camera === selected)} direct={direct.includes(selected)}
    wake={<FaceIdCameras selectedCamera={selected} frigateCameras={discovery.data.frigate.cameras} reload={reload} />}
    readiness={<FrigateSetupCard item={readiness.data?.cameras?.find(item => item.camera === selected)} onApplied={() => { reload(); readiness.reload(); }} />}
    setup={setupApi} walkTest={walkTest} onSaved={reload} onClose={close}
    advanced={<><ViewStep selectedCamera={selected} discovery={discovery.data} status={status.data} reload={reload} reloadStatus={status.reload} /><IntercomPage fixedCamera={selected} compact /></>} />;
  return <section className="setup-product">
    <PageHeader title="הגדרת המערכת" description="חבר מצלמות, הוסף אנשים ובדוק שהזיהוי מתאים למקום שלך." />
    {requested && !cameras.includes(requested) && <p className="error" role="alert">המצלמה המבוקשת אינה זמינה. בחר מצלמה מהרשימה.</p>}
    {walk?.active && <div className="camera-check-note" role="status"><b>בדיקה פעילה במצלמה {walk.camera}</b><span>בקשות ל־Access1 ממצלמה זו מושהות למשך הבדיקה.</span>
      <button className="button secondary" onClick={() => startCamera(walk.camera)}>חזרה לבדיקה</button>
      <button className="button secondary" disabled={busy} onClick={() => run(async () => { await setupApi("walk-test/stop", { camera: walk.camera, started_at: walk.started_at }); walkTest.reload(); })}>עצירת בדיקה</button></div>}
    {external ? <ExternalRecorderNote navigate={navigate} />
      : (!discovery.data?.frigate?.reachable || !discovery.data?.mqtt?.configured) && <ConnectStep discovery={discovery.data} reload={reload} />}
    <FaceIdCameras frigateCameras={discovery.data.frigate.cameras} reload={reload} />
    <Panel><div className="panel-heading"><h2>המצלמות שלך</h2><span className="muted">הגדרה ובדיקה במקום אחד</span>
      {standalone && <button className="button secondary" onClick={() => setSearching(!searchOpen)} aria-expanded={searchOpen}>מצלמות ומקליטים ברשת</button>}</div>
      {searchOpen && <SiteCameras existing={cameras} reload={reload} onAdded={name => { setSearching(false); startCamera(name); }}
        frigateAvailable={!external && Boolean(discovery.data?.frigate?.reachable)} />}
      <div className="setup-camera-list">{cameras.map(name => {
        const camera = discovery.data.frigate.cameras.find(item => item.camera === name);
        const enabled = direct.includes(name) || camera?.used_by_faceid;
        const checked = status.data.cameras?.find(item => item.camera === name)?.status === "validated";
        return <div key={name}><Camera /><span><b>{name}</b><small>{!enabled ? "הזיהוי כבוי" : checked ? "התמונה אושרה · בדיקת זיהוי זמינה" : "ממתינה להגדרה ובדיקה"}</small></span>
          <button className="button secondary" disabled={busy} onClick={() => run(async () => {
            if (!enabled) { await api(`cameras/${encodeURIComponent(name)}/enabled`, { method: "POST", body: JSON.stringify({ enabled: true }) }); reload(); }
            startCamera(name);
          })}>{enabled ? "הגדרה ובדיקה" : "חיבור ובדיקה"}</button></div>;
      })}{!cameras.length && <p className="muted">{standalone ? "עדיין אין מצלמות. חפשו מצלמות ברשת, או הוסיפו מצלמה בחיבור ידני." : "לא נמצאו מצלמות. בדוק את החיבור או הוסף מצלמה בחיבור ידני."}</p>}</div>
    </Panel>
    <Panel><div className="setup-next-actions"><div><Users /><h2>מי צריך להיות מזוהה?</h2><p className="muted">הוסף אנשים ותמונות ברורות. אפשר לעדכן אותם בכל עת.</p><button className="button secondary" onClick={() => navigate("people")}>ניהול אנשים</button></div>
      <div><DoorOpen /><h2>בקרת כניסה</h2><p className="muted">חיבור אופציונלי. זיהוי אנשים זמין גם ללא בקרת כניסה.</p><button className="button secondary" onClick={() => navigate("access1")}>חיבור בקרת כניסה</button></div></div></Panel>
    <details className="camera-check-service" onToggle={event => setServiceOpen(event.currentTarget.open)}><summary>חיבורים וכלי התקנה מתקדמים</summary>
      {serviceOpen && <>{external ? <ExternalRecorderNote navigate={navigate} /> : <ConnectStep discovery={discovery.data} reload={reload} />}
      {standalone && !external && <ConnectionTest />}
      <SiteTransfer reloadStatus={status.reload} />
      {status.data.rollback_available && <button className="button secondary" disabled={busy} onClick={() => run(async () => { await setupApi("rollback", {}); reload(); }, "השינוי האחרון בוטל")}>ביטול שינוי ההגדרה האחרון</button>}</>}
    </details>
    {readiness.data?.cameras?.some(item => item.proposal) && <Panel><h3>שימוש בזרם המוגדר ב־Frigate</h3>
      <label><input type="checkbox" checked={trustFrigate} onChange={event => setTrustFrigate(event.target.checked)} />אני נותן אמון ברשת הווידאו המקומית</label>
      {readiness.data.cameras.filter(item => item.proposal).map(item => <button key={item.camera} className="button secondary" disabled={busy || !trustFrigate} onClick={() => run(async () => {
        await setupApi(`cameras/${encodeURIComponent(item.camera)}/use-frigate`, { trust: true }); reload(); readiness.reload();
      })}>שימוש בזרם של {item.camera}</button>)}
      <p className="muted">אחרי השמירה, פתחו הגדרה ובדיקה כדי לאשר את התמונה.</p>
    </Panel>}
    {readiness.data && !readiness.data.can_finish && <Panel><h3>בדיקות שנותרו</h3>
      {readiness.data.blockers.map((item, index) => <p key={index}>{item.camera ? `${item.camera}: ` : ''}{{camera_not_ready:'המצלמה דורשת הגדרה',walk_test_needed:'נדרשת בדיקת זיהוי',no_camera:'לא הוגדרה מצלמה',people_needed:'נדרש אדם עם לפחות שלוש תמונות'}[item.reason] || item.reason}</p>)}
      <label><input type="checkbox" checked={acknowledge} onChange={event => setAcknowledge(event.target.checked)} />הבנתי שהבדיקות לא הושלמו; סיום ההגדרה אינו אישור שהזיהוי או בקרת הכניסה מוכנים.</label>
    </Panel>}
    {status.data.state !== "completed" && <Panel><label><input type="checkbox" checked={backup} onChange={event => setBackup(event.target.checked)} />גיבוי אוטומטי בכל לילה (מומלץ). נשמרים 7 הגיבויים האחרונים, ואפשר לשנות זאת בהגדרות.</label></Panel>}
    {status.data.state !== "completed" && <div className="button-row"><button className="button primary" disabled={busy || !readiness.data || (!readiness.data.can_finish && !acknowledge)} onClick={() => run(async () => { await api("settings", { method: "POST", body: JSON.stringify({ backup_enabled: backup }) }); await setupApi("complete", acknowledge ? { acknowledge_incomplete: true } : {}); status.reload(); navigate("home"); })}>סיום הגדרה</button></div>}
  </section>;
}

import React, { useState } from "react";
import {
  Activity, AlertTriangle, Bot, Check, CheckCircle2, Copy, Cpu, Database,
  Gauge, HardDrive, HeartPulse, Home, MemoryStick, MessageSquare, Radio,
  RefreshCw, Server, ShieldCheck, Users, Wifi,
} from "lucide-react";
import { api, assetUrl } from "../api.js";
import { useResource } from "../hooks.js";
import { hasPermission } from "../permissions.js";
import { Badge, Empty, ErrorState, Loading, Metric, PageHeader, Panel, dateTime, percent, useToast } from "../ui.jsx";

const BACKEND_LABELS = {
  auto: "אוטומטי", cpu: "ONNX Runtime CPU", cuda: "CUDA",
  openvino: "OpenVINO (ONNX Runtime)", openvino_gpu: "OpenVINO GPU", openvino_cpu: "OpenVINO CPU",
};
const FALLBACK_LABELS = {
  ort_accelerator_setup_failed: "אתחול ההאצה ב־ONNX Runtime נכשל",
  ort_accelerator_unavailable: "ONNX Runtime הפעיל את המודלים במעבד בלבד",
  openvino_unavailable: "OpenVINO אינו מותקן או זמין",
  openvino_discovery_failed: "בדיקת התקני OpenVINO נכשלה",
  openvino_no_supported_devices: "OpenVINO לא מצא התקן נתמך",
  openvino_gpu_unavailable: "OpenVINO לא מצא GPU זמין",
  openvino_gpu_setup_failed: "בדיקת האתחול של המודלים על ה־GPU נכשלה",
  openvino_cpu_setup_failed: "בדיקת האתחול של המודלים על המעבד נכשלה",
  openvino_gpu_runtime_failed: "ה־GPU הפסיק לפעול במהלך הזיהוי",
  openvino_cpu_runtime_failed: "מנוע OpenVINO במעבד הפסיק לפעול במהלך הזיהוי",
};

function NativeSummary({ performance = {}, scheduler }) {
  const frames = Object.entries(performance.native_frames || {});
  if (!frames.length) return null;
  const overlap = scheduler?.overlap;
  const ms = n => Number.isFinite(n) ? Math.round(n) + " ms" : "—";
  return <Panel>
    <div className="panel-heading"><h2>זיהוי לפי מצלמה</h2>
      <small>{overlap?.enabled ? "תזמון GPU אוטומטי" : "תזמון רגיל"}</small></div>
    <div className="metrics-grid compact">{frames.map(([camera, row]) => {
      const time = performance.native_detection_to_recognition?.[camera];
      const { ready = 0, distant = 0, weak = 0 } = row.grades || {};
      const grades = ready + distant + weak;
      const notes = [];
      if (grades >= 5 && distant > grades / 2) notes.push("רוב הפנים רחוקות");
      if (grades >= 5 && weak > grades / 2) notes.push("כדאי לבדוק זווית ותאורה");
      if (row.wait?.samples >= 5 && row.wait.p95_ms > 50) notes.push("המתנה למנוע בעומס");
      if (!notes.length) notes.push(time ? "חציון מגילוי עד זיהוי" : "ממתין לזיהוי ראשון");
      return <Metric key={camera} label={camera} value={ms(time?.p50_ms)} note={notes.join(" · ")} />;
    })}</div>
    <details><summary>פירוט זמנים ועומס</summary>
      <p>חציון מגילוי עד אישור. פירוט העומס מבוסס על עד 128 תמונות אחרונות לכל מצלמה. ההמתנה לגלאי עשויה להתחיל לפני בחירת התמונה.</p>
      {overlap?.enabled && <p>חישובים חופפים בין מצלמות מאז ההפעלה · {overlap.pairs || 0}</p>}
      <p>השהיות קצרות של ניתוח הקלטות לטובת זיהוי חי · {performance.archive_pacing?.yields || 0}</p>
      {frames.map(([camera, row]) => {
        const before = performance.native_detection_to_candidate?.[camera];
        const quality = performance.native_first_quality_to_recognition?.[camera];
        const total = performance.native_detection_to_recognition?.[camera]?.samples || 0;
        const { ready = 0, distant = 0, weak = 0 } = row.grades || {};
        return <div key={camera} className="setting-row"><div><b>{camera} · {row.wait?.samples || 0} תמונות</b>
          <span>המתנה למנוע P95 {ms(row.wait?.p95_ms)} · לגלאי {ms(row.detect_wait?.p95_ms)} · לזהות {ms(row.embed_wait?.p95_ms)}</span>
          <span>חציון חישוב · גילוי {ms(row.detect?.p50_ms)} · זהות {ms(row.embed?.p50_ms)}</span>
          <span>דגימות פנים · {distant} רחוקות · {weak} חלשות · {ready} איכותיות</span>
          <span>חציון עד להתאמה הראשונה {ms(before?.p50_ms)} · {before?.samples || 0} מתוך {total} זיהויים</span>
          <span>מהתמונה האיכותית הראשונה עד אישור P95 {ms(quality?.p95_ms)} · {quality?.samples || 0} מתוך {total} זיהויים</span>
        </div></div>;
      })}
    </details>
  </Panel>;
}

function NativeTiming({ camera, timing, performance }) {
  const detection = performance.native_detection_to_recognition?.[camera];
  const quality = performance.native_quality_to_recognition?.[camera];
  const candidate = performance.native_candidate_to_recognition?.[camera];
  const rebound = performance.native_rebound_to_recognition?.[camera];
  const continuous = performance.native_continuous_to_recognition?.[camera];
  const ms = value => Math.round(value) + " ms";
  const note = row => "חציון · P95 " + ms(row.p95_ms) + " · ";
  if (!detection) return <Metric label={camera + " · זיהוי חי מהתעוררות"} value={ms(timing.p50_ms)} note={note(timing) + timing.samples + " זיהויים"} />;
  return <>
    <Metric label={camera + " · מגילוי ראשון עד זיהוי"} value={ms(detection.p50_ms)} note={note(detection) + detection.samples + " זיהויים"} />
    {continuous && <Metric label={camera + " · מתחילת הרצף האחרון עד אישור"} value={ms(continuous.p50_ms)}
      note={note(continuous) + continuous.samples + " מתוך " + detection.samples + " זיהויים"} />}
    {rebound && <Metric label={camera + " · מחידוש המעקב עד זיהוי"} value={ms(rebound.p50_ms)}
      note={note(rebound) + rebound.samples + " מתוך " + detection.samples + " זיהויים"} />}
    {candidate && <Metric label={camera + " · מהתאמה ראשונה עד אישור"} value={ms(candidate.p50_ms)}
      note={note(candidate) + candidate.samples + " זיהויים"} />}
    <Metric label={camera + " · מתמונה איכותית עד זיהוי"} value={quality ? ms(quality.p50_ms) : "—"}
      note={(quality ? note(quality) : "") + (quality?.samples || 0) + " מתוך " + detection.samples + " זיהויים"} />
  </>;
}

export function HealthPage({ session } = {}) {
  const canAdmin = hasPermission(session, '*');
  const health = useResource("health", { poll: 10000 });
  const toast = useToast();
  const report = useResource("system-report", { poll: 20000, enabled: canAdmin });
  if (health.loading || (canAdmin && report.loading)) return <Loading text="בודק את כל רכיבי המערכת…" />;
  if (health.error || (canAdmin && report.error)) return <ErrorState error={health.error || report.error} retry={() => { health.reload(); if (canAdmin) report.reload(); }} />;
  const h = health.data || {};
  if (!canAdmin) return <>
    <PageHeader eyebrow="תקינות" title="מצב FaceID" description="בדיקת זמינות בסיסית. פרטי חיבורים ואבחון זמינים למנהל המערכת." actions={<button className="button secondary" onClick={health.reload}><RefreshCw />רענון</button>} />
    <Panel><h2>{h.status === 'ok' ? 'FaceID זמין' : 'מצב השירות לא דווח'}</h2><p>גרסה {h.version || '—'}</p></Panel>
    <Metric icon={Gauge} label="ממתינים לבדיקה" value={h.queue ?? '—'} />
  </>;
  const startCamerasOver = async () => {
    if (!confirm("להתחיל מחדש את הגדרות כל המצלמות? הקובץ הפגום יישמר בצד, ויהיה צורך להגדיר שוב כל מצלמה ולאשר מחדש מצלמות דלת. אם יש גיבוי, עדיף למזג אותו.")) return;
    try { await api("cameras/settings/start-over", { method: "POST", headers: { "X-Access1-Pairing": "1" } }); toast("הגדרות המצלמות התחילו מחדש"); health.reload(); } catch (error) { toast(error.message, "error"); }
  };
  const r = report.data || {};
  const frigateOptional = r.frigate?.configured === false;
  const mqttOptional = r.mqtt?.configured === false;
  const frigateOk = frigateOptional || r.frigate?.reachable === true;
  const mqttOk = mqttOptional || r.mqtt?.connected === true;
  const runtime = r.advanced?.runtime || h.runtime || {};
  const engine = h.engine || {};
  const hardware = engine.hardware;
  const activeBackend = BACKEND_LABELS[hardware?.active_backend] || hardware?.active_backend;
  const provider = engine.models?.recognition?.providers?.join(", ") || engine.providers?.join(", ") || runtime.provider || h.provider;
  const checks = [
    ["FaceID", true, `גרסה ${h.version || "—"}`],
    ["Frigate", frigateOk, frigateOptional ? "אופציונלי · לא הוגדר" : frigateOk
      ? (r.frigate?.tls_verified ? "החיבור פעיל ואימות TLS מופעל" : "החיבור פעיל; אימות TLS כבוי — בדקו את הגדרת Secure במחבר Access1")
      : r.frigate?.error || (r.frigate?.http_status ? `Frigate HTTP ${r.frigate.http_status}` : "החיבור לא אומת")],
    ["Home Assistant / MQTT", mqttOk, mqttOptional ? "אופציונלי · לא הוגדר" : mqttOk ? "מחובר לברוקר; רישום הישויות נבדק ב־Home Assistant" : r.mqtt?.connected === false ? "אין חיבור פעיל לברוקר" : "מצב החיבור לא דווח"],
    ["מנוע זיהוי", Boolean(activeBackend || provider || h.backend), activeBackend || provider || h.backend || "לא דווח"],
    ...(h.watchdog?.checks?.device_recovery?.stalled ? [["התאוששות המאיץ", false, "הכנת המודלים מתעכבת. הזיהוי ממשיך במצב גיבוי"]] : []),
    ...(h.watchdog?.checks?.device_recovery?.overlap_lost ? [["שיתוף GPU", false, "בדיקת העיבוד המקביל נכשלה. המצלמות מעובדות בזו אחר זו"]] : []),
    ...(h.watchdog?.checks?.device_recovery?.degraded || hardware?.fallback_reason?.endsWith("_runtime_failed") ? [["מאיץ הזיהוי", false, "המאיץ נכשל ו־FaceID פועל לאט יותר. ינסה לחזור אליו לבד כשאין אדם מול המצלמות"]] : []),
    ...(h.watchdog?.checks?.self_restart ? [["הפעלה מחדש אוטומטית", false, `מנוע הזיהוי נתקע ו־FaceID הופעל מחדש לבד (${new Date(h.watchdog.checks.self_restart * 1000).toLocaleString("he-IL")})`]] : []),
    ...(h.damaged_people?.length ? [["גלריית האנשים", false, `תיקיות פגומות שאינן משתתפות בזיהוי: ${h.damaged_people.join(", ")}. מיזוג של גיבוי מחזיר אותם`]] : []),
    ...(h.camera_settings_damaged ? [["הגדרות מצלמות", false, "הקובץ פגום ולכן אי אפשר לשמור. מיזוג של גיבוי מחזיר את ההגדרות, או התחילו מחדש"]] : []),
  ];
  return <>
    <PageHeader eyebrow="תקינות" title="תקינות המערכת" description={checks.every(([, ok]) => ok) ? "כל הרכיבים תקינים" : "יש רכיבים שדורשים בדיקה"} actions={<button className="button secondary" onClick={() => { health.reload(); report.reload(); }}><RefreshCw />בדיקה מחדש</button>} />
    <div className="metrics-grid"><Metric icon={Gauge} label="תור בדיקה" value={h.queue || 0} note="תמונות ממתינות לאישור" tone={h.queue > 100 ? "amber" : "green"} /><Metric icon={Activity} label="בעיבוד עכשיו" value={h.processing || 0} note={`${h.open_events || 0} אירועים פתוחים`} tone="turquoise" /><Metric icon={Users} label="אנשים" value={h.persons || 0} note="גלריות פעילות" tone="purple" /><Metric icon={Database} label="עבודות רקע" value={h.pending_jobs?.length || h.pending_jobs || 0} note="פעולות ארוכות שנשמרות" tone="amber" /></div>
    <Panel className="health-list"><div className="panel-heading"><div><span className="eyebrow">שירותים</span><h2>בדיקת חיבורים</h2></div></div>{checks.map(([name, ok, note]) => <div className="health-row" key={name}><span className={ok ? "good" : "bad"}>{ok ? <CheckCircle2 /> : <AlertTriangle />}</span><div><b>{name}</b><small>{note}</small></div><Badge tone={ok ? "success" : "danger"}>{ok ? "תקין" : "דורש טיפול"}</Badge></div>)}{h.camera_settings_damaged && <button className="button danger-ghost" onClick={startCamerasOver}>התחלה מחדש של הגדרות המצלמות</button>}</Panel>
    <NativeSummary performance={h.performance} scheduler={engine.scheduler} />
    <Panel><details><summary>מדידות מהירות ומנוע</summary><p>InsightFace {engine.runtime?.insightface || "—"} · {engine.model_pack || "—"} · {provider || "לא דווח"}{engine.native_precision && ` · ${engine.native_precision === "f16" ? "FP16" : engine.native_precision === "f32" ? "FP32" : engine.native_precision}`}</p><div className="metrics-grid compact"><Metric label="עיבוד תמונה — חציון" value={engine.inference?.p50_ms == null ? "—" : `${Math.round(engine.inference.p50_ms)} ms`} /><Metric label="עיבוד תמונה — P95" value={engine.inference?.p95_ms == null ? "—" : `${Math.round(engine.inference.p95_ms)} ms`} note={`${engine.inference?.samples || 0} מדידות · ${engine.inference?.failures || 0} שגיאות`} /><Metric label="המתנת תמונות בתור — P95" value={h.performance?.snapshot_queue_wait?.p95_ms == null ? "—" : `${Math.round(h.performance.snapshot_queue_wait.p95_ms)} ms`} /><Metric label="קליפים בתור נפרד" value={h.performance?.clip_queue ?? "—"} />{Object.entries(h.performance?.native_live_to_recognition || {}).map(([camera, timing]) => <NativeTiming key={camera} camera={camera} timing={timing} performance={h.performance} />)}{[["native_model_wait", "המתנה למנוע"], ["native_model_compute", "חישוב במנוע"]].map(([key, label]) => {
      const timing = h.performance?.[key];
      return timing?.samples ? <Metric key={key} label={`זיהוי מקומי · ${label}`} value={`${Math.round(timing.p50_ms)} ms`} note={`חציון לפריים · P95 ${Math.round(timing.p95_ms)} ms · ${timing.samples} מדידות`} /> : null;
    })}<Metric label="אירוע MQTT עד זיהוי — P95" value={h.performance?.mqtt_to_recognition?.p95_ms == null ? "—" : `${Math.round(h.performance.mqtt_to_recognition.p95_ms)} ms`} note="מקבלת האירוע ב־MQTT" /><Metric label="זיהוי עד דיווח — P95" value={h.performance?.confirmed_to_notification?.p95_ms == null ? "—" : `${Math.round(h.performance.confirmed_to_notification.p95_ms)} ms`} note="עד הכנסה לתור הפרסום" /></div><p>זמן הגילוי והאיכות מתחיל בקבלת התמונה בשרת. הרצף האחרון מתחיל בתמונת הפנים השימושית הראשונה אחרי האיפוס האחרון של הדגימות. זמן האישור מתחיל בהתאמה הראשונה לאותו אדם. מדד האיכות כולל פנים חדות בזווית מתאימה ובגודל 64 פיקסלים לפחות. המדידות אינן כוללות השהיית צילום במצלמה או פתיחת דלת.</p></details></Panel>
    <div className="health-columns"><Panel><div className="panel-heading"><div><span className="eyebrow">ביצועים</span><h2>עומס ומשאבים</h2></div></div><div className="resource-list"><div><Cpu /><span><b>מעבד / ספק הרצה</b><small>{hardware
      ? `בחירה: ${BACKEND_LABELS[hardware.requested_backend] || hardware.requested_backend} · פעיל: ${activeBackend}`
      : provider || "לא דווח"}</small>
      {hardware && <>
        <small>תקציב מעבד זמין לתהליך: {hardware.cpu_budget} · תהליכוני זיהוי במעבד: {hardware.effective_cpu_threads || "ברירת המחדל של המנוע"}</small>
        {hardware.openvino_devices?.length > 0 && <small>התקני OpenVINO שזוהו: {hardware.openvino_devices.join(", ")}</small>}
        {hardware.fallback_reason && <small>סיבת המעבר: {FALLBACK_LABELS[hardware.fallback_reason] || hardware.fallback_reason}</small>}
      </>}</span></div><div><MemoryStick /><span><b>זיכרון</b><small>{runtime.memory || "מנוהל אוטומטית"}</small></span></div><div><HardDrive /><span><b>אחסון ראיות</b><small>{r.storage?.evidence || "מדיניות שמירה מוגבלת פעילה"}</small></span></div></div></Panel><Panel><div className="panel-heading"><div><span className="eyebrow">אבחון</span><h2>המלצה נוכחית</h2></div></div>{checks.every(([, ok]) => ok) ? <Empty icon={ShieldCheck} title="אין צורך בפעולה" text="החיבורים פעילים, התורים בשליטה והמנוע מגיב." /> : <div className="guidance">{checks.filter(([, ok]) => !ok).map(([name]) => <div key={name}><AlertTriangle />בדוק את החיבור של {name} בהגדרות התוסף</div>)}</div>}</Panel></div>
  </>;
}

const automationIdeas = [
  { icon: Home, title: "מישהו מהבית הגיע", trigger: "זיהוי אדם מוכר", action: "הדלקת תאורה, עדכון מצב בית ושליחת הודעה", sensor: "binary_sensor.faceid_person_present" },
  { icon: ShieldCheck, title: "אדם לא מוכר בכניסה", trigger: "אירוע unknown במצלמת כניסה", action: "צילום התראה והפעלת תאורת חוץ", sensor: "sensor.faceid_last_unknown" },
  { icon: MessageSquare, title: "מי נראה לאחרונה", trigger: "שינוי חיישן אדם", action: "הודעה עם שם המצלמה, שעה וציון", sensor: "sensor.faceid_<person>_last_seen" },
  { icon: AlertTriangle, title: "חשד להצגת תמונה", trigger: "spoof_suspected", action: "התראה קריטית ללא פתיחת דלת", sensor: "sensor.faceid_liveness_status" },
];

export function AutomationsPage() {
  const health = useResource("health");
  const users = useResource("users");
  const [copied, setCopied] = useState("");
  const toast = useToast();
  const copy = async (value, id) => { await navigator.clipboard.writeText(value); setCopied(id); toast("שם הישות הועתק"); window.setTimeout(() => setCopied(""), 1800); };
  const mqtt = health.data?.mqtt || {};
  const mqttOptional = mqtt.configured === false;
  const mqttKnown = typeof mqtt.connected === "boolean";
  if (health.loading || users.loading) return <Loading />;
  if (health.error || users.error) return <ErrorState error={health.error || users.error} retry={() => { health.reload(); users.reload(); }} />;
  return <>
    <PageHeader eyebrow="Home Assistant" title="אוטומציות" description="אירוע הזיהוי נשלח מיד לאחר אישור הזהות, ללא המתנה לסיום האירוע." />
    <Panel className="integration-status"><span className={`integration-icon ${mqttOptional ? "" : mqttKnown ? mqtt.connected ? "good" : "bad" : ""}`}><Radio /></span><div><h2>{mqttOptional ? "MQTT אופציונלי · לא הוגדר" : !mqttKnown ? "מצב החיבור אינו זמין" : mqtt.connected ? "Home Assistant מחובר" : "MQTT אינו מחובר"}</h2><p>{mqttOptional ? "חיבור MQTT נדרש רק לפרסום אירועים לאוטומציות. זיהוי במצלמות ישירות פועל בלעדיו." : !mqttKnown ? "מנהל המערכת יכול לבדוק את מצב MQTT במסך התקינות." : mqtt.connected ? "החיבור לברוקר פעיל. בדוק את הישויות באינטגרציית MQTT ב־Home Assistant." : "בדוק את פרטי MQTT בהגדרות התוסף."}</p></div><Badge tone={mqttOptional || !mqttKnown ? "neutral" : mqtt.connected ? "success" : "danger"}>{mqttOptional ? "אופציונלי" : !mqttKnown ? "לא דווח" : mqtt.connected ? "פעיל" : "דורש טיפול"}</Badge></Panel>
    <div className="automation-grid">{automationIdeas.map((item, index) => <Panel key={item.title}><span className={`automation-icon tone-${index}`}><item.icon /></span><h2>{item.title}</h2><div className="automation-flow"><span><small>כאשר</small>{item.trigger}</span><i>←</i><span><small>אז</small>{item.action}</span></div><button className="entity-copy" onClick={() => copy(item.sensor, String(index))}><code>{item.sensor}</code>{copied === String(index) ? <Check /> : <Copy />}</button></Panel>)}</div>
    <Panel><div className="panel-heading"><div><span className="eyebrow">ישויות לפי אדם</span><h2>{users.data?.users?.length || 0} אנשים זמינים לאוטומציות</h2></div></div><div className="entity-table">{(users.data?.users || []).map((person) => <div key={person.slug}><span className="entity-avatar">{person.photo ? <img src={assetUrl(person.photo)} alt="" /> : person.name.slice(0, 2)}</span><span><b>{person.name}</b><small>מיקום אחרון, זמן, נוכחות, הופעות וציון ממוצע</small></span><code>sensor.faceid_{person.slug}_last_seen</code><button className="icon-button" onClick={() => copy(`sensor.faceid_${person.slug}_last_seen`, person.slug)}>{copied === person.slug ? <Check /> : <Copy />}</button></div>)}</div></Panel>
  </>;
}

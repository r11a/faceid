import React, { useEffect, useState } from "react";
import { Cpu, Download, Gauge, Play, ScanFace, Square, X } from "lucide-react";
import { api, assetUrl } from "../api.js";
import { useResource } from "../hooks.js";
import { Badge, Empty, ErrorState, Loading, Metric, PageHeader, Panel, dateTime, useToast } from "../ui.jsx";

// 6.9.8 resources view. Measurement only: nothing here changes recognition or settings, except the
// dial switch (a UI preference), the native detector test (measurement) and the 6.9.9 keep-open switch.
const adminPost = (path, body) => api(path, {
  method: "POST", headers: { "Content-Type": "application/json", "X-FaceID-Setup": "1" }, body: JSON.stringify(body || {}),
});

const num = (value, digits = 0) => value == null ? "—" : Number(value).toFixed(digits);
export const coreShare = (value, cores) => value == null ? null : Math.round(value / Math.max(1, cores || 1));
const gpuVideo = camera => camera.gpu?.video ?? null;
const CONSUMERS = { native: "גלאי FaceID", event: "אירוע", page: "עמוד מצלמות", preview: "תצוגה מקדימה", warm: "החזקה חמה", kept: "פתוח תמיד" };
const SOURCES = { snapshots: "תמונות Frigate", frigate_restream: "Restream", direct_rtsp: "RTSP ישיר" };
const MODES = { event: "אירוע", presence: "נוכחות", continuous: "רציף" };

export function usePageVisible() {
  const [visible, setVisible] = useState(() => typeof document === "undefined" || document.visibilityState !== "hidden");
  useEffect(() => {
    if (typeof document === "undefined" || typeof document.addEventListener !== "function") return undefined;
    const update = () => setVisible(document.visibilityState !== "hidden");
    update();  // 6.9.9: a page loaded in the background must not stay "hidden" if the event was missed
    document.addEventListener("visibilitychange", update);
    return () => document.removeEventListener("visibilitychange", update);
  }, []);
  return visible;
}

/** Cameras with a stream or recent recognition work, largest share of FaceID's work first. */
export function activeCameras(data) {
  return (data?.cameras || []).filter(camera => camera.active || camera.recognition_ms_per_s > 0)
    .sort((a, b) => (b.share_pct || 0) - (a.share_pct || 0));
}

function Bar({ value, max }) {
  const width = max > 0 && value > 0 ? Math.max(3, Math.min(100, (value / max) * 100)) : 0;
  return <span className="resource-bar" aria-hidden="true"><i style={{ width: `${width}%` }} /></span>;
}

export const RING_COLORS = ["var(--accent)", "var(--green)", "var(--blue)", "var(--purple)"];
const RING_WIDTH = 7, RING_GAP = 3, OUTER = 60;

/** One concentric ring per active camera (busiest outermost); each ring is that camera's share of the work. */
export function CameraRings({ cameras, cpu, gpu }) {
  const shown = cameras.slice(0, RING_COLORS.length);
  const label = `FaceID מעבד ${cpu == null ? "לא זמין" : `${cpu}%`}, GPU ${gpu == null ? "לא זמין" : `${Math.round(gpu)}%`}. ` +
    (shown.length ? shown.map(camera => `${camera.camera} ${Math.round(camera.share_pct || 0)}%`).join(", ") : "אין מצלמה פעילה");
  return <svg className="resource-rings" viewBox="0 0 132 132" role="img" aria-label={label}>
    {(shown.length ? shown : [null]).map((camera, index) => {
      const r = OUTER - index * (RING_WIDTH + RING_GAP);
      const length = 2 * Math.PI * r;
      const share = camera ? Math.max(0, Math.min(100, camera.share_pct || 0)) : 0;
      return <g key={camera?.camera || "idle"}>
        <circle cx="66" cy="66" r={r} className="resource-ring-track" strokeWidth={RING_WIDTH} />
        {share > 0 && <circle cx="66" cy="66" r={r} fill="none" stroke={RING_COLORS[index]} strokeWidth={RING_WIDTH} strokeLinecap="round"
          strokeDasharray={`${(share / 100) * length} ${length}`} transform="rotate(-90 66 66)" data-camera={camera.camera} />}
      </g>;
    })}
    <text x="66" y="64" className="resource-rings-cpu">{cpu == null ? "—" : `${cpu}%`}</text>
    <text x="66" y="82" className="resource-rings-gpu">GPU {gpu == null ? "—" : `${Math.round(gpu)}%`}</text>
  </svg>;
}

/** Expand the busiest cameras using the same measurement as the resources page. */
export function ResourceDial({ view }) {
  const [open, setOpen] = useState(false);
  const data = view.data;
  const cpu = data ? coreShare(data.faceid_cpu_pct, data.cores) : null;
  const gpu = data ? (data.igpu_busy_pct ?? data.faceid_gpu?.video ?? null) : null;
  const cameras = activeCameras(data);
  return <aside className={`resource-dial ${open ? "open" : ""}`} aria-label="שימוש במשאבים">
    <button className="resource-dial-face" onClick={() => setOpen(!open)} aria-expanded={open} aria-label="פירוט משאבים לפי מצלמה">
      <CameraRings cameras={cameras} cpu={cpu} gpu={gpu} />
    </button>
    {open && <div className="resource-dial-panel">
      <header><b>משאבים לפי מצלמה</b><button className="icon-button" onClick={() => setOpen(false)} aria-label="סגירה"><X /></button></header>
      {!data ? <small>{view.error ? "המדידה לא זמינה כרגע" : "מודד…"}</small> : !cameras.length ? <small>אין מצלמה פעילה כרגע</small> : cameras.map((camera, index) =>
        <div className="resource-dial-row" key={camera.camera}>
          <span><i className="resource-dot" style={{ background: RING_COLORS[index] || "var(--muted)" }} />{camera.camera}</span><b>{num(camera.share_pct)}%</b>
          <small>מעבד {num(camera.decode_cpu_pct)}% ליבה · מנוע {num(camera.engine_pct)}%{gpuVideo(camera) != null ? ` · פענוח GPU ${num(gpuVideo(camera))}%` : ""}</small></div>)}
      {data?.native_test && <div className="resource-dial-row"><span>בדיקת גלאי</span><small>{num(data.native_test.cpu_pct)}% ליבה</small></div>}
      <small className="resource-dial-note">טבעת לכל מצלמה פעילה: אורכה הוא חלק המצלמה מעבודת FaceID (פענוח + מנוע זיהוי). במרכז: FaceID מכלל {data?.cores || "—"} הליבות; GPU: {data?.igpu_busy_pct != null ? "זמן מחוץ לשינה עמוקה (RC6) בכל השרת" : "פענוח של FaceID"}.</small>
    </div>}
  </aside>;
}

function DialSwitch({ preferences }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const on = preferences.data?.resource_dial === true;
  const toggle = async () => {
    setBusy(true);
    try { await adminPost("ui/preferences", { resource_dial: !on }); preferences.reload(); toast(!on ? "מד המשאבים מוצג" : "מד המשאבים הוסתר"); }
    catch (error) { toast(error.message || "השמירה נכשלה", "error"); }
    finally { setBusy(false); }
  };
  return <div className="setting-row"><div><b>מד משאבים לפי מצלמה</b><span>מציג CPU ו־GPU של FaceID ואת המצלמות העמוסות ביותר.</span></div>
    <button className={`switch ${on ? "on" : ""}`} disabled={busy || preferences.loading} aria-pressed={on} aria-label="מד משאבים לפי מצלמה" onClick={toggle}><i /></button></div>;
}

function KeepOpenSwitch({ camera, config, reload }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const on = config.keep_open === true;
  const stream = config.observation_source && config.observation_source !== "snapshots";
  if (config.event_source === "native") return <div className="setting-row"><div><b>הזרם של גלאי FaceID</b>
    <span>הגלאי מחזיק את הזרם פתוח בין אירועים כל עוד הזיהוי במצלמה פעיל.</span></div></div>;
  const toggle = async () => {
    setBusy(true);
    try { await adminPost(`cameras/${encodeURIComponent(camera)}/keep-open`, { enabled: !on }); reload(); toast(!on ? "שמירת הזרם פתוח הופעלה" : "שמירת הזרם פתוח כובתה"); }
    catch (error) { toast(error.message || "השמירה נכשלה", "error"); }
    finally { setBusy(false); }
  };
  return <div className="setting-row"><div><b>וידאו פתוח תמיד</b>
    <span>{config.native_shadow ? "במצב השוואה, גלאי FaceID מחובר ברציפות. המתג שומר גם את זרם אירועי Frigate פתוח בין אירועים." : stream ? "שמירת החיבור בין אירועים חוסכת את זמן פתיחת הזרם ומפעילה פענוח רציף." : "זמין רק למצלמה במקור זרם (Restream או RTSP ישיר) עם אמון ברשת המקומית."}</span></div>
    <button className={`switch ${on ? "on" : ""}`} disabled={busy || (!stream && !on)} aria-pressed={on} aria-label={`וידאו פתוח תמיד ב־${camera}`} onClick={toggle}><i /></button></div>;
}

function CameraRow({ camera, max, reload }) {
  const c = camera.config || {};
  const decode = c.decode || {};
  const consumers = Object.entries(camera.consumers || {}).filter(([, on]) => on).map(([key]) => CONSUMERS[key]);
  return <div className="resource-camera">
    <div className="resource-camera-head"><b>{camera.camera}</b>
      <Badge tone={camera.active ? "success" : "neutral"}>{camera.active ? (camera.state === "streaming" ? "זרם פעיל" : camera.state) : "לא פעילה"}</Badge>
      {!c.enabled && <Badge tone="warning">כבויה</Badge>}</div>
    <Bar value={camera.share_pct || 0} max={max} />
    <dl className="resource-facts">
      <div><dt>חלק מעבודת FaceID</dt><dd>{num(camera.share_pct)}%</dd></div>
      <div><dt>מעבד: פענוח וזרם</dt><dd>{camera.decode_cpu_pct == null ? "—" : `${num(camera.decode_cpu_pct)}% ליבה`}</dd></div>
      <div><dt>GPU פענוח</dt><dd>{gpuVideo(camera) == null ? "—" : `${num(gpuVideo(camera))}%`}</dd></div>
      <div><dt>מנוע זיהוי</dt><dd>{num(camera.engine_pct)}% מזמן המנוע · {num(camera.recognition_ms_per_s)} ms/ש׳</dd></div>
      <div><dt>פריימים בכל הקוראים</dt><dd>{camera.fps == null ? "—" : `${num(camera.fps, 1)} בשנייה`}{camera.reader_count > 1 ? ` · ${camera.reader_count} קוראים` : ""}</dd></div>
      <div><dt>רזולוציה</dt><dd>{camera.width ? `${camera.width}×${camera.height}` : "—"}</dd></div>
      <div><dt>מקור</dt><dd>{SOURCES[c.observation_source] || c.observation_source || "—"}</dd></div>
      <div><dt>Restream</dt><dd dir="ltr">{c.restream || "—"}{c.restream_chosen ? " ✓" : ""}</dd></div>
      <div><dt>פענוח פעיל</dt><dd>{{ gpu: "GPU", cpu: "מעבד", mixed: "GPU ומעבד" }[camera.decoder] || "—"}</dd></div>
      <div><dt>הגדרות פענוח</dt><dd>{decode.gpu_decode ? "GPU" : "מעבד"} · {decode.decode_width || "רוחב מקורי"} · כל {decode.decode_step} ({decode.source === "camera" ? "מצלמה" : "כללי"})</dd></div>
      <div><dt>פנים מינימום</dt><dd>{c.min_face_px ?? "—"} / לילה {c.night_min_face_px ?? "—"} px
        {c.event_source === "native" && c.liveness_mode === "local_only" && !c.native_shadow &&
          c.night_min_face_px > Math.max(32, c.min_face_px) && <small> · לפי תאורת הפנים, עד מינימום {Math.max(32, c.min_face_px)} px בתמונה חדה</small>}</dd></div>
      <div><dt>מצב זיהוי</dt><dd>{MODES[c.recognition_mode] || c.recognition_mode || "—"}{c.fast_recognition ? " · מהיר" : ""}</dd></div>
      <div><dt>חיוּת</dt><dd>{c.liveness_mode === "local_only" ? "כבויה · זיהוי מקומי בלבד" : c.liveness_mode || "—"}</dd></div>
      <div><dt>בשימוש</dt><dd>{consumers.length ? consumers.join(", ") : "—"}</dd></div>
    </dl>
    <KeepOpenSwitch camera={camera.camera} config={c} reload={reload} />
  </div>;
}

function NativeTest({ cameras }) {
  const toast = useToast();
  const status = useResource("resources/native-test", { poll: 3000 });
  const [form, setForm] = useState({ camera: "", fps: 4, minutes: 30 });
  const [busy, setBusy] = useState(false);
  const choices = cameras.filter(camera => camera.config?.restream).map(camera => camera.camera);
  const camera = form.camera || choices[0] || "";
  const data = status.data;
  const run = async work => {
    setBusy(true);
    try { await work(); status.reload(); } catch (error) { toast(error.message || "הפעולה נכשלה", "error"); } finally { setBusy(false); }
  };
  const summary = data?.summary || {};
  return <Panel className="native-test">
    <div className="panel-heading"><div><span className="eyebrow">מדידה בלבד</span><h2>בדיקת גלאי פנים עצמאי</h2></div>
      {data?.running && <Badge tone="info">פועלת: {data.camera} · {data.fps} fps</Badge>}</div>
    <p className="workspace-info-line">גלאי הפנים של FaceID רץ על זרם המצלמה בקצב קבוע, ואירועי Frigate משמשים כהשוואה: מי רואה אדם ראשון, ובכמה. הבדיקה לא מפעילה זיהוי, לא שולחת בקשה ל־Access1 ולא משנה הגדרות. בזמן אירוע אדם הגלאי שלה נעצר, והיא רושמת את הפנים שהזיהוי החי כבר מצא במצלמה הזו. בזמן הבדיקה הווידאו של המצלמה נשאר פתוח, ולכן זיהויים מהירים מהרגיל; היא גם תופסת את התצוגה המקדימה היחידה (תמונת שלב 3 של מצלמה אחרת לא תיטען).</p>
    {status.loading ? <Loading /> : status.error ? <ErrorState error={status.error} retry={status.reload} /> : <>
      {!data?.running && <div className="inline-form">
        <label>מצלמה<select value={camera} onChange={event => setForm({ ...form, camera: event.target.value })}>{choices.map(name => <option key={name}>{name}</option>)}</select></label>
        <label>קצב<select value={form.fps} onChange={event => setForm({ ...form, fps: Number(event.target.value) })}>{(data?.rates || [2, 4, 8]).map(rate => <option key={rate} value={rate}>{rate} fps</option>)}</select></label>
        <label>משך (דקות)<input type="number" min="1" max={data?.max_minutes || 1440} value={form.minutes} onChange={event => setForm({ ...form, minutes: Number(event.target.value) })} dir="ltr" /></label>
        <button className="button primary" disabled={busy || !camera} onClick={() => run(() => adminPost("resources/native-test", { camera, fps: form.fps, minutes: Math.round(form.minutes) }))}><Play />התחל בדיקה</button>
      </div>}
      {data?.running && <div className="button-row"><button className="button secondary" disabled={busy} onClick={() => run(() => adminPost("resources/native-test/stop"))}><Square />עצור בדיקה</button>
        <small>מסתיימת ב־{dateTime(data.ends_at)}</small></div>}
      {(data?.running || data?.finish_reason) && <div className="metrics-grid compact">
        <Metric icon={ScanFace} label="פריימים שנבדקו" value={summary.frames ?? 0} note={`${summary.face_frames ?? 0} עם פנים · ${summary.live_frames ?? 0} מהזיהוי החי`} />
        <Metric icon={Gauge} label="קצב בפועל" value={summary.achieved_fps == null ? "—" : `${num(summary.achieved_fps, 1)} fps`} note={`התבקש ${summary.requested_fps ?? data?.fps ?? "—"} fps`} />
        <Metric icon={Gauge} label="זמן זיהוי פנים" value={summary.det_ms_p50 == null ? "—" : `${summary.det_ms_p50} ms`} note={summary.det_ms_p95 == null ? "" : `p95 ${summary.det_ms_p95} ms`} />
        <Metric label="הופעות מול אירועי Frigate" value={`${summary.matched ?? 0} / ${summary.frigate_events ?? 0}`} note={summary.face_before_frigate_seconds_median == null ? "אין התאמה עדיין" : `הפנים נראו ${summary.face_before_frigate_seconds_median} ש׳ לפני Frigate (חציון)`} tone="turquoise" />
        <Metric label="פנים בלי אירוע Frigate" value={summary.faces_without_frigate_event ?? 0} note={`אירועי Frigate בלי פנים: ${summary.frigate_events_without_face ?? 0}`} tone="red" />
        <Metric label="הושהתה" value={`${num(summary.paused_seconds)} ש׳`} note={`ויתרה לזיהוי חי ${summary.yielded ?? 0} פעמים`} />
      </div>}
      {data?.finish_reason && !data.running && <p className="workspace-info-line">הבדיקה הסתיימה ({data.finish_reason === "time_up" ? "הזמן הסתיים" : data.finish_reason === "stopped" ? "נעצרה" : `שגיאה ${data.error || ""}`}).</p>}
      {data?.log_available && <a className="button secondary" href={assetUrl("api/resources/native-test/log")} download><Download />הורדת היומן (JSONL)</a>}
    </>}
  </Panel>;
}

export function ResourcesPage() {
  const preferences = useResource("ui/preferences");
  const visible = usePageVisible();
  const view = useResource("resources", { poll: 2000, enabled: visible });
  const data = view.data;
  const cameras = data?.cameras || [];
  const max = Math.max(1, ...cameras.map(camera => camera.share_pct || 0));
  return <section className="resources-page">
    <PageHeader eyebrow="ניהול" title="משאבים ואבחון" description="כמה מעבד ו־GPU כל מצלמה צורכת, ואיך היא מוגדרת. המספרים נמדדים כל 2 שניות." />
    <Panel><DialSwitch preferences={preferences} />{preferences.data?.resource_dial && <ResourceDial view={view} />}</Panel>
    {!data ? (view.error ? <ErrorState error={view.error} retry={view.reload} /> : <Loading text="מודד משאבים…" />) : <>
      <div className="metrics-grid">
        <Metric icon={Cpu} label="FaceID מעבד" value={data.faceid_cpu_pct == null ? "—" : `${coreShare(data.faceid_cpu_pct, data.cores)}%`} note={`${num(data.faceid_cpu_pct)}% ליבה מתוך ${data.cores} ליבות`} />
        <Metric icon={Cpu} label="כל השרת" value={data.system_cpu_pct == null ? "—" : `${num(data.system_cpu_pct)}%`} note="כולל Frigate ו־Home Assistant" tone="turquoise" />
        <Metric icon={Gauge} label="iGPU מחוץ למצב שינה" value={data.igpu_busy_pct == null ? "לא זמין" : `${num(data.igpu_busy_pct)}%`} note="כל השרת · זמן מחוץ ל־RC6, כולל Frigate" tone="blue" />
        <Metric icon={Gauge} label="GPU של FaceID" value={data.faceid_gpu ? `${num(data.faceid_gpu.render)}%` : "—"} note="מודלים (render)" tone="blue" />
        <Metric label="FaceID אחר" value={`${num(data.faceid_other_cpu_pct)}% ליבה`} note={`מנוע זיהוי, ממשק ורקע · ללא מצלמה ${num(data.other_recognition_ms_per_s)} ms/ש׳`} tone="red" />
      </div>
      <Panel><div className="panel-heading"><div><span className="eyebrow">לפי מצלמה</span><h2>{cameras.length} מצלמות</h2></div></div>
        {cameras.length ? <div className="resource-cameras">{cameras.map(camera => <CameraRow key={camera.camera} camera={camera} max={max} reload={view.reload} />)}</div>
          : <Empty icon={Gauge} title="אין מצלמות" text="הפעילו מצלמה באשף ההגדרה." />}
        <p className="workspace-info-line">מעבד: "% ליבה", 100% הוא ליבה אחת מלאה. מנוע זיהוי: אחוז מזמן מנוע הזיהוי (GPU או מעבד, לפי המנוע), לא מעבד. חלק מעבודת FaceID = פענוח + מנוע, יחסית לשאר המצלמות (זה אורך הטבעת במד המשאבים). GPU פענוח נמדד ממוני הקרנל של תהליך הפענוח; כשהמונים לא זמינים מוצג "—".</p>
      </Panel>
      <NativeTest cameras={cameras} />
    </>}
  </section>;
}

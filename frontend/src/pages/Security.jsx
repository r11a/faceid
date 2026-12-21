import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle, Camera, Check, CircleDot, DoorOpen, Eye, EyeOff, ImageOff,
  KeyRound, LockKeyhole, Play, RefreshCw, Save, ScanFace, ShieldCheck, SlidersHorizontal,
  UserPlus, Users, X,
} from "lucide-react";
import { api, assetUrl } from "../api.js";
import { useResource } from "../hooks.js";
import { hasPermission } from "../permissions.js";
import { Badge, Empty, ErrorState, Loading, Metric, Modal, PageHeader, Panel, dateTime, percent, useToast } from "../ui.jsx";

const roleLabels = {
  observation: "צפייה בלבד",
  entry: "כניסה",
  exit: "יציאה",
  entry_exit: "כניסה ויציאה",
  restricted: "אזור מוגבל",
  intercom: "אינטרקום",
};
const modeLabels = { standard: "רגילה", intercom: "אינטרקום מאובטח" };
const recognitionModes = {
  event: { label: "לפי אירוע", description: "זיהוי פנים בעקבות אירוע אדם מ־Frigate." },
  presence: { label: "כל עוד Frigate רואה אדם", description: "בדיקות פנים חוזרות בזמן ש־Frigate מדווח על אדם במצלמה." },
  continuous: { label: "תמיד", description: "בדיקות פנים לאורך כל הזמן, גם ללא אירוע מ־Frigate. צורך יותר משאבי עיבוד." },
};

const samplingLabels = {
  fetching: "קורא תמונה חיה", sampling: "הסריקה פעילה", faces_rejected: "פנים נמצאו אך נפסלו",
  waiting: "ממתין לגילוי אדם ב־Frigate", no_frame: "מקור התמונה אינו זמין",
  invalid_frame: "התקבלה תמונה לא תקינה", unchanged_frame: "ממתין לתמונה חדשה", error: "שגיאה בסריקה",
};
const rejectionLabels = { small_face: "פנים קטנות מדי", weak_detection: "גילוי פנים חלש", low_quality: "איכות פנים נמוכה" };

function CameraSamplingStatus({ camera }) {
  const health = useResource("health", { poll: 3000 });
  if ((camera.recognition_mode || "event") === "event") return null;
  const status = health.data?.performance?.camera_sampling?.cameras?.[camera.camera];
  const stream = health.data?.performance?.camera_sampling?.streams?.[camera.camera];
  return <div className="guidance" role="status">
    <b>{!camera.enabled ? "הזיהוי במצלמה כבוי" : health.error ? "לא ניתן לקרוא את מצב הסריקה" : samplingLabels[status?.state] || "ממתין להפעלת הסריקה"}</b>
    {status?.source && <p>{status.source === "main_stream" ? "מקור: זרם ראשי" : "מקור: זרם גילוי של Frigate"}{status.frame_width ? ` · ${status.frame_width}×${status.frame_height}` : ""}</p>}
    {stream && <p>{stream.state === "streaming" ? `חיבור רציף פעיל · גיל הפריים שהתקבל ${stream.age_ms} אלפיות שנייה` : ["connecting", "catching_up"].includes(stream.state) ? "מכין חיבור רציף ותמונה עדכנית" : "החיבור הרציף אינו זמין; צילום חלופי עשוי להיות איטי"}</p>}
    {status?.frame_width && <p>בתמונה האחרונה: {status.visible_faces} פנים · {status.usable_faces} מתאימות לזיהוי · הגדולות ביותר {status.largest_face_px}px · מינימום {status.min_face_px}px</p>}
    {Object.entries(status?.rejected_reasons || {}).map(([reason, count]) => <p key={reason}>{rejectionLabels[reason] || reason}: {count}</p>)}
    {status?.frame_processing_ms != null && <p>זמן הבדיקה האחרונה: {(status.frame_processing_ms / 1000).toFixed(2)} שניות. המרווח שהוגדר הוא מינימום; הקצב בפועל תלוי במקור התמונה ובעומס.</p>}
    {status?.state === "no_frame" && status.source === "main_stream" && <p>נדרש זרם חי מוגדר ב־Frigate ותמיכה בצילום מהזרם הראשי עם הרשאת מנהל ב־Frigate.</p>}
  </div>;
}

export function LiveFrame({ camera, refreshKey = 0, controls = false, autoRefresh = controls, onFrameState }) {
  const [failed, setFailed] = useState(false);
  const [tick, setTick] = useState(0);
  const [measuring, setMeasuring] = useState(false);
  const [analysis, setAnalysis] = useState(null);
  const [error, setError] = useState(null);
  const [ratio, setRatio] = useState(16 / 9);
  const timer = useRef(null);
  const wasMeasuring = useRef(false);
  // Double buffering: the next frame loads off-screen and replaces the visible
  // one only when complete, so refreshes and brief source gaps never blank it.
  // Each frame is fetched once into memory and shown from there: the frame route
  // is no-store, so pointing the visible image at its URL would download it again
  // and blank the picture while that second request runs.
  const preload = typeof Image !== "undefined" && typeof fetch === "function"
    && typeof URL !== "undefined" && typeof URL.createObjectURL === "function";
  const [shown, setShown] = useState(null);
  const shownRef = useRef(null);
  const failures = useRef(0);
  const lastGood = useRef(0);
  const frameUrl = useMemo(() => assetUrl(`api/cameras/${encodeURIComponent(camera)}/frame?_=${Date.now()}-${refreshKey}-${tick}`), [camera, refreshKey, tick]);
  const hidden = () => typeof document !== "undefined" && document.hidden;
  const queueFrame = (delay = 500) => {
    clearTimeout(timer.current);
    if (!autoRefresh || measuring) return;
    timer.current = setTimeout(() => hidden() ? queueFrame() : setTick(value => value + 1), delay);
  };
  useEffect(() => {
    if (wasMeasuring.current && !measuring) setTick(value => value + 1);
    wasMeasuring.current = measuring;
    setFailed(false); setAnalysis(null); setError(null);
    onFrameState?.(false);
    return () => clearTimeout(timer.current);
  }, [camera, refreshKey, measuring]);
  const show = url => {
    const previous = shownRef.current;
    shownRef.current = url;
    setShown(url);
    if (previous?.startsWith("blob:")) URL.revokeObjectURL(previous);
  };
  useEffect(() => { show(null); setRatio(16 / 9); failures.current = 0; lastGood.current = 0; }, [camera]);
  useEffect(() => () => { if (shownRef.current?.startsWith("blob:")) URL.revokeObjectURL(shownRef.current); }, []);
  useEffect(() => {
    if (!preload || measuring) return;
    let live = true;
    const controller = new AbortController();
    const fail = () => {
      if (!live) return;
      failures.current += 1;
      onFrameState?.(false);
      // Keep the last picture through brief gaps; report only a sustained outage.
      if (!lastGood.current || (failures.current >= 3 && Date.now() - lastGood.current > 5000)) setFailed(true);
      queueFrame(failures.current >= 3 ? 1000 : 500);
    };
    (async () => {
      let url = null;
      try {
        const response = await fetch(frameUrl, { cache: "no-store", signal: controller.signal });
        if (!response.ok) throw new Error(`frame_${response.status}`);
        url = URL.createObjectURL(await response.blob());
        const image = new Image();
        image.decoding = "async";
        await new Promise((resolve, reject) => { image.onload = resolve; image.onerror = reject; image.src = url; });
        // Decode before swapping so the browser never paints an undecoded frame.
        if (typeof image.decode === "function") await image.decode().catch(() => {});
        if (!live) { URL.revokeObjectURL(url); return; }
        failures.current = 0; lastGood.current = Date.now();
        show(url); setFailed(false);
        onFrameState?.(true);
        if (image.naturalWidth) setRatio(image.naturalWidth / image.naturalHeight);
        queueFrame();
      } catch (failure) {
        if (url) URL.revokeObjectURL(url);
        if (failure?.name !== "AbortError") fail();
      }
    })();
    return () => { live = false; controller.abort(); };
  }, [frameUrl, measuring]);
  useEffect(() => {
    if (!measuring) return;
    let stopped = false, next;
    const controller = new AbortController();
    const sample = async () => {
      if (hidden()) { next = setTimeout(sample, 500); return; }
      const start = Date.now();
      try {
        const result = await api(`cameras/${encodeURIComponent(camera)}/analyze?include_preview=true`, { signal: controller.signal });
        if (stopped) return;
        if (!result?.preview?.startsWith("data:image/jpeg;base64,")) throw new Error("תמונת המדידה אינה זמינה — לא מוצגות מסגרות על תמונה אחרת");
        // 6.9.3: decode the measured picture before it replaces the visible one, as plain
        // frames already are; swapping in an undecoded picture painted a blank flash.
        if (preload) {
          const image = new Image();
          image.decoding = "async";
          await new Promise((resolve, reject) => { image.onload = resolve; image.onerror = reject; image.src = result.preview; });
          if (typeof image.decode === "function") await image.decode().catch(() => {});
          if (stopped) return;
        }
        setAnalysis({ ...result, elapsed: Date.now() - start }); setError(null);
      } catch (failure) {
        if (stopped || failure?.name === "AbortError") return;
        // Keep the last measured picture (without its face boxes) through a failed sample,
        // so the view does not jump back to the plain picture and flash.
        setAnalysis(current => current && { ...current, faces: [] }); setError(failure?.message || "measurement failed");
      }
      if (!stopped) next = setTimeout(sample, 250);
    };
    sample();
    return () => { stopped = true; clearTimeout(next); controller.abort(); };
  }, [camera, refreshKey, measuring]);
  const result = measuring ? analysis : null;
  const sourceLabel = {snapshots:"תמונת תצוגה של מקור התמונות",frigate_restream:"זרם Frigate המוגדר לזיהוי",direct_rtsp:"RTSP ישיר המוגדר לזיהוי"}[result?.source];
  return <div className="camera-calibration">
    {controls && <div className="muted">{sourceLabel || "מקור הכיול: מקור הזיהוי השמור למצלמה"} · מדידה בלבד, ללא בקשת גישה</div>}
    {controls && <div className="calibration-toolbar"><button className={`button ${measuring ? "secondary" : "primary"}`} onClick={() => setMeasuring(value => !value)}><ScanFace />{measuring ? "עצירת מדידת פנים" : "מדידת פנים מתעדכנת"}</button><span role="status">{measuring ? error ? `הבדיקה נכשלה: ${error}` : result ? `גודל פנים · סף ${result.min_face_px}px · בדיקה ${result.elapsed}ms` : "מודד פנים…" : "תמונות מתעדכנות · הפעל מדידה להצגת גודל הפנים"}</span></div>}
    <div className="live-frame" style={{ aspectRatio: result ? `${result.width} / ${result.height}` : ratio }}>
      {(result?.preview || (preload ? shown : frameUrl)) && <img src={result?.preview || (preload ? shown : frameUrl)} decoding="async" onLoad={preload ? undefined : event => { setFailed(false); onFrameState?.(true); if (!measuring) { const image = event.currentTarget; if (image?.naturalWidth) setRatio(image.naturalWidth / image.naturalHeight); queueFrame(); } }} onError={() => { setFailed(true); onFrameState?.(false); queueFrame(2000); }} alt={`תמונה ממצלמת ${camera}`} />}
      {failed && !result && <div className="frame-error"><ImageOff /><b>אין תמונה זמינה</b><span>מנסה לקבל תמונה חדשה</span></div>}
      {result?.faces?.map((face, index) => { const [x1, y1, x2, y2] = face.box; return <span className={`face-box ${face.usable ? "good" : "bad"}`} key={index} style={{ left: `${x1 / result.width * 100}%`, top: `${y1 / result.height * 100}%`, width: `${(x2 - x1) / result.width * 100}%`, height: `${(y2 - y1) / result.height * 100}%` }}><b>{Math.round(face.face_px)} px</b></span>; })}
    </div>
    {result && <div className="analysis-strip" role="status"><strong>{result.width}×{result.height} · {result.faces?.length || 0} פנים</strong>{!result.faces?.length && <span>לא נמצאו פנים — הסתכל אל המצלמה</span>}{result.faces?.map((face, index) => <Badge key={index} tone={face.usable ? "success" : "warning"}>פנים {index + 1}: {Math.round(face.face_px)}px · הסף {result.min_face_px}px{face.rejection_reason ? ` · ${rejectionLabels[face.rejection_reason]}` : " · גודל ואיכות מתאימים"}</Badge>)}</div>}
  </div>;
}

export function CamerasPage({ navigate = page => { location.hash = `/${page}`; }, session } = {}) {
  const canAdmin = hasPermission(session, "*");
  const studio = useResource("cameras/studio?days=7");
  const [selected, setSelected] = useState(null);
  const [refresh, setRefresh] = useState(0);
  const toast = useToast();
  useEffect(() => { if (!selected && studio.data?.cameras?.length) setSelected(studio.data.cameras[0].camera); }, [studio.data, selected]);
  const current = studio.data?.cameras?.find((item) => item.camera === selected);
  const toggle = async (camera, enabled) => {
    try { await api(`cameras/${encodeURIComponent(camera)}/enabled`, { method: "POST", body: JSON.stringify({ enabled }) }); toast(enabled ? "המצלמה חוברה לזיהוי" : "המצלמה הוצאה מעיבוד FaceID"); studio.reload(); }
    catch (error) { toast(error.message, "error"); }
  };
  if (studio.loading) return <Loading text="טוען מצלמות מ־Frigate…" />;
  if (studio.error) return <ErrorState error={studio.error} retry={studio.reload} />;
  return <section className="camera-console">
    <PageHeader eyebrow="מצלמות" title="מצלמות" description="המצלמות שלך, התמונה שלהן והגדרה פשוטה במקום אחד." actions={canAdmin && <button className="button primary" onClick={() => navigate("setup")}>הוספה והגדרה</button>} />
    <div className="camera-workspace">
      <Panel className="camera-list"><div className="panel-heading"><div><span className="eyebrow">מקורות</span><h2>{studio.data?.cameras?.length || 0} מצלמות</h2></div></div>{(studio.data?.cameras || []).map((camera) => <button className={selected === camera.camera ? "active" : ""} onClick={() => { setSelected(camera.camera); }} key={camera.camera}><span className={`camera-state ${camera.enabled ? "on" : "off"}`}><Camera /></span><span><b>{camera.camera}</b><small>{roleLabels[camera.role] || "זיהוי אנשים"}</small></span><Badge tone={camera.enabled ? "success" : "neutral"}>{camera.enabled ? "הזיהוי מופעל" : "הזיהוי כבוי"}</Badge></button>)}</Panel>
      {current ? <Panel className="camera-stage"><div className="panel-heading"><div><span className="eyebrow">תצוגה חיה</span><h2>{current.camera}</h2></div><div><button className="button secondary" onClick={() => setRefresh((value) => value + 1)}><RefreshCw />רענון</button></div></div><LiveFrame camera={current.camera} autoRefresh refreshKey={`${refresh}-${current.high_resolution}-${current.recognition_mode}-${current.observation_source}`} />{canAdmin && <><div className="button-row"><button className="button primary" onClick={() => navigate(`setup?camera=${encodeURIComponent(current.camera)}`)}><ScanFace />הגדרה ובדיקה</button></div><details className="camera-check-service"><summary>הגדרות זיהוי ופרטים מתקדמים</summary><CameraSamplingStatus camera={current} /><CameraSettings key={current.camera} camera={current} onSaved={studio.reload} onToggle={toggle} /></details></>}</Panel> : <Empty icon={Camera} title="אין מצלמות" text="FaceID לא קיבל כרגע רשימת מצלמות מ־Frigate." />}
    </div>
  </section>;
}

// 7.6.16: why a door camera asks for no door at the moment.
const doorReasons = {
  camera_changed: "החיבור ל־Access1 או כתובת המצלמה השתנו. הפעילו שוב כדי לאשר את המצלמה הזו.",
  camera_stream_missing: "FaceID לא מוצא ב־Frigate את הזרם שאושר לדלת. בדקו את Frigate, או בחרו זרם בהגדרת המצלמה והפעילו שוב.",
  camera_disabled: "הזיהוי במצלמה כבוי.",
  liveness_unavailable: "בדיקת החיוּת אינה זמינה.",
  local_network_trust_required: "יש לאשר אמון ברשת הווידאו המקומית בהגדרות המצלמה.",
  camera_transport_untrusted: "תמונות מ־Frigate דורשות HTTPS מאומת וכניסה לחשבון.",
  access1_update_required: "נדרש עדכון Access1 כדי להשתמש במצלמה לפתיחת דלת.",
  access1_answer_invalid: "התקבלה תשובה לא תקינה מ־Access1. מנסה שוב.",
  access1_refused: "Access1 דחה את העדכון. מנסה שוב.",
  access1_credentials_invalid: "Access1 דחה את החיבור. חברו את FaceID מחדש.",
  access1_requests_disabled: "בקשות FaceID כבויות ב־Access1.",
  door_pool_outdated: "FaceID שוחזר מגיבוי ישן. בדקו את מצלמות הדלת, כבו והפעילו אחת מהן כדי לאשר.",
  camera_settings_unreadable: "לא ניתן לקרוא את הגדרות המצלמות.",
  restart_required: "שחזור גיבוי לא הסתיים. הפעילו מחדש את FaceID.",
  request_journal_unavailable: "יומן הבקשות אינו מוכן. מנסה שוב.",
};

function DoorUse({ camera, onSaved }) {
  const access = useResource("access1", { poll: 5000 });
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  const on = Boolean(camera.access1_door);
  const connected = Boolean(access.data?.enabled);
  const { state, reason } = access.data?.door_states?.[camera.camera] || {};
  const change = async () => {
    const endLocal = !on && camera.liveness_mode === "local_only";
    if (endLocal && !window.confirm("המצלמה מוגדרת לזיהוי מקומי בלבד. כמצלמת דלת היא תבקש כניסה מ־Access1, תדרוש חיוּת ותשלח התראות ו־MQTT כמו שאר המצלמות. כיבוי יחזיר אותה לזיהוי מקומי בלבד. להמשיך?")) return;
    setBusy(true);
    try {
      await api("access1/door-camera", { method: "POST", headers: { "X-Access1-Pairing": "1" },
        body: JSON.stringify({ camera: camera.camera, enabled: !on, end_local_only: endLocal }) });
      toast(on ? "המצלמה לא תבקש פתיחת דלת" : "המצלמה מאושרת לשימוש בדלת");
      onSaved(); access.reload();
    } catch (error) {
      toast(error.message === "access1_not_connected" ? "חברו קודם את FaceID ל־Access1"
        : error.message === "camera_unavailable" ? "המצלמה אינה זמינה כרגע" : error.message, "error");
    } finally { setBusy(false); }
  };
  const status = !on && state !== "blocked" ? (connected ? "כבוי. המצלמה לא מבקשת פתיחת דלת." : "חברו קודם את FaceID ל־Access1.")
    : state === "assigned" ? "משויכת לקורא ב־Access1"
    : state === "waiting_assignment" ? "ממתינה לשיוך: ב־Access1 פתחו דלתות ← קורא ובחרו את המצלמה"
    : state === "blocked" ? doorReasons[reason] || reason
    : "ממתינה לסנכרון עם Access1";
  return <div className="setting-row important">
    <div><b>שימוש כמצלמת דלת ב־Access1</b><span role="status">{status}</span></div>
    <button type="button" role="switch" aria-checked={on} aria-label={`שימוש כמצלמת דלת ${camera.camera}`} className={`switch ${on ? "on" : ""}`} disabled={busy || (!on && !connected)} onClick={change}><i /></button>
  </div>;
}

function CameraSettings({ camera, onSaved, onToggle }) {
  const [form, setForm] = useState({ ...camera });
  const toast = useToast();
  const streamObservation = (form.observation_source || "snapshots") !== "snapshots";
  const recognitionMode = streamObservation ? "event" : (form.recognition_mode || "event");
  useEffect(() => setForm({ ...camera }), [camera]);
  const save = async () => {
    try { await api(`cameras/${encodeURIComponent(camera.camera)}/profile`, { method: "POST", ...(form.observation_source ? {headers: {"X-Access1-Pairing":"1"}} : {}), body: JSON.stringify({ ...form, direct_rtsp_url: form.direct_rtsp_url || undefined, min_face_px: Number(form.min_face_px), night_min_face_px: Number(form.night_min_face_px || form.min_face_px), burst_frames: Number(form.burst_frames || 3), recognition_mode: recognitionMode, recognition_interval_seconds: Number(form.recognition_interval_seconds ?? .5), recognition_rearm_seconds: Number(form.recognition_rearm_seconds ?? 2) }) }); toast("הגדרות המצלמה נשמרו"); onSaved(); }
    catch (error) { toast(error.message, "error"); }
  };
  return <div className="camera-settings">
    <div className="setting-row important camera-settings-header">
      <div><b>זיהוי במצלמה</b><span>כיבוי מפסיק את הזיהוי האוטומטי במצלמה ב־FaceID</span></div>
      <button type="button" role="switch" aria-checked={Boolean(camera.enabled)} aria-label={`זיהוי במצלמה ${camera.camera}`} className={`switch ${camera.enabled ? "on" : ""}`} onClick={() => onToggle(camera.camera, !camera.enabled)}><i /></button>
    </div>
    <DoorUse camera={camera} onSaved={onSaved} />
    <label>מקור תצפית / Observation source<select aria-label="Observation source" value={form.observation_source || "snapshots"} onChange={e => setForm({ ...form, observation_source:e.target.value })}>
      <option value="snapshots">תמונות קיימות / Existing snapshots</option><option value="frigate_restream">שידור Frigate / Frigate restream</option><option value="direct_rtsp">מצלמה ישירה / Direct RTSP</option>
    </select></label>
    {form.observation_source && form.observation_source !== "snapshots" && <>
      <p>מקורות שידור פועלים לפי אירוע בלבד; סריקה תמידית וסריקה בנוכחות אדם זמינות במקור התמונות הקיימות. אירוע אדם ב־Frigate מתחיל תצפית. נדרשות לפחות 3 תמונות שונות עם זהות וחיוּת תואמות. אין מעבר אוטומטי למקור אחר.</p>
      <label className="face-check"><input type="checkbox" aria-label="Trust local video network" checked={form.trust_local_video_network === true} onChange={e => setForm({...form,trust_local_video_network:e.target.checked})}/><span>אני סומך על רשת הווידאו המקומית / Trust local video network</span></label>
      <p>ראיות זרם ברשת מקומית / Local-network stream evidence: נבדקת הגעה מקומית מוגבלת בזמן, לא זמן הצילום במצלמה. הצפנת Access1 אינה מאמתת את נתיב הווידאו.</p>
    </>}
    {form.observation_source === "direct_rtsp" && <>
      <label>כתובת RTSP פרטית / Private RTSP address<input type="password" autoComplete="new-password" aria-label="Direct RTSP address" value={form.direct_rtsp_url || ""} placeholder={form.direct_rtsp_configured ? "נשמרה כתובת — השאר ריק לשמירה / Saved; leave empty to retain" : "rtsp://user:password@private-ip:554/path"} onChange={e => setForm({...form,direct_rtsp_url:e.target.value,clear_direct_rtsp:false})}/></label>
      <p>הכתובת נשמרת בשרת בלבד. כדי למחוק אותה, בחרו מקור אחר וסמנו מחיקה.</p>
    </>}
    {form.direct_rtsp_configured && form.observation_source !== "direct_rtsp" && <label><input type="checkbox" aria-label="Clear saved RTSP address" checked={!!form.clear_direct_rtsp} onChange={e => setForm({...form,clear_direct_rtsp:e.target.checked,direct_rtsp_url:undefined})}/>מחיקת כתובת RTSP שמורה / Clear saved RTSP</label>}
    <label>מתי לזהות פנים<select aria-label="מתי לזהות פנים" disabled={streamObservation} value={recognitionMode} onChange={e => setForm({ ...form, recognition_mode: e.target.value })}>{Object.entries(recognitionModes).map(([value, item]) => <option value={value} key={value}>{item.label}</option>)}</select></label>
    <p>{recognitionModes[recognitionMode]?.description}</p>
    {recognitionMode !== "event" && <>
      <p>הזיהוי החוזר מיועד לניטור ולהתראות על הופעות חדשות. פתיחת דלת ממשיכה לדרוש את אימות הגישה המאובטח הקיים.</p>
      <div className="settings-columns">
        <label>מרווח בין בדיקות (שניות)<input aria-label="מרווח בין בדיקות (שניות)" type="number" min="0.25" max="5" step="0.25" value={form.recognition_interval_seconds ?? .5} onChange={e => setForm({ ...form, recognition_interval_seconds: e.target.value })} /></label>
        <label>היעדרות פנים לפני הופעה חדשה (שניות)<input aria-label="היעדרות פנים לפני הופעה חדשה (שניות)" type="number" min="1" max="30" step="0.5" value={form.recognition_rearm_seconds ?? 2} onChange={e => setForm({ ...form, recognition_rearm_seconds: e.target.value })} /></label>
      </div>
      <p>פנים שחוזרות לאחר הזמן שנקבע ייחשבו להופעה חדשה, גם אם הוסתרו לזמן קצר.</p>
    </>}
    <div className="settings-columns">
      <label>תפקיד המצלמה<select value={form.role || "observation"} onChange={(e) => setForm({ ...form, role: e.target.value })}>{Object.entries(roleLabels).map(([value, label]) => <option value={value} key={value}>{label}</option>)}</select></label>
      <label>מצב עבודה<select value={form.mode || "standard"} onChange={(e) => setForm({ ...form, mode: e.target.value })}>{Object.entries(modeLabels).map(([value, label]) => <option value={value} key={value}>{label}</option>)}</select></label>
      <label className="range-label"><span>גודל פנים מינימלי <b>{form.min_face_px}px</b></span><input type="range" min="24" max="240" step="4" value={form.min_face_px} onChange={(e) => setForm({ ...form, min_face_px: e.target.value })} /></label>
      <label>הגנת חיוּת<select value={form.liveness_mode || "off"} disabled={Boolean(form.access1_door)} onChange={(e) => setForm({ ...form, liveness_mode: e.target.value })}><option value="local_only">זיהוי מקומי בלבד — ללא חיוּת, כניסה או MQTT</option><option value="off">כבויה</option><option value="advisory">מסייעת בלבד</option><option value="required">חובה — חסימה ללא אישור</option></select>{form.access1_door && <small>מצלמת דלת ב־Access1: בדיקת חיוּת היא חובה</small>}</label>
    </div>
    <div className="camera-options" role="group" aria-label="אפשרויות זיהוי">
      {recognitionMode === "event" && <label className="face-check"><input type="checkbox" checked={Boolean(form.fast_recognition)} onChange={e => setForm({ ...form, fast_recognition: e.target.checked })} /><span><b>זיהוי מהיר</b><small>פחות המתנה, אותם ספי אישור</small></span></label>}
      <label className="face-check"><input type="checkbox" checked={Boolean(form.high_resolution)} onChange={e => setForm({ ...form, high_resolution: e.target.checked })} /><span><b>תמונות מלאות</b><small>{recognitionMode === "event" ? "מ־Frigate, נדרש לראיות גישה חיות" : "חיבור רציף לזרם הראשי ב־Frigate לקבלת תמונות ללא פתיחת צילום מחדש"}</small></span></label>
      <label className="face-check"><input type="checkbox" checked={Boolean(form.critical)} onChange={e => setForm({ ...form, critical: e.target.checked })} /><span><b>מצלמה קריטית</b><small>התראה בכל אירוע עם זיהוי פנים</small></span></label>
    </div>
    <div className="camera-settings-actions"><button className="button primary" onClick={save}><Save />שמירת הגדרות</button></div>
  </div>;
}

export function IntercomPage({ fixedCamera, compact = false }) {
  const intercom = useResource("intercom");
  const studio = useResource("cameras/studio");
  const [camera, setCamera] = useState(fixedCamera || "");
  const [testing, setTesting] = useState(false);
  const [result, setResult] = useState(null);
  const previewUrl = useMemo(() => result?.preview_url ? assetUrl(`${result.preview_url}&v=${Date.now()}`) : null, [result]);
  const toast = useToast();
  const candidates = studio.data?.cameras || [];
  useEffect(() => { if (!camera) setCamera(intercom.data?.cameras?.[0]?.camera || candidates[0]?.camera || ""); }, [intercom.data, candidates, camera]);
  const profile = candidates.find((item) => item.camera === camera) || intercom.data?.cameras?.find((item) => item.camera === camera);
  const markIntercom = async () => {
    if (!profile) return;
    try { await api(`cameras/${encodeURIComponent(camera)}/profile`, { method: "POST", body: JSON.stringify({ ...profile, min_face_px: Number(profile.min_face_px || 120), night_min_face_px: Number(profile.night_min_face_px || profile.min_face_px || 120), burst_frames: Number(profile.burst_frames || 5), mode: "intercom", role: "intercom", high_resolution: true, require_second_factor: true, liveness_mode: profile.liveness_mode || "required" }) }); toast(`${camera} הוגדרה כמצלמת אינטרקום`); intercom.reload(); studio.reload(); }
    catch (error) { toast(error.message, "error"); }
  };
  const test = async () => {
    setTesting(true); setResult(null);
    try { setResult(await api(`intercom/${encodeURIComponent(camera)}/capture`, { method: "POST" })); }
    catch (error) { toast(error.message, "error"); }
    finally { setTesting(false); }
  };
  if (intercom.loading || studio.loading) return <Loading text="טוען מצלמות כניסה…" />;
  if (intercom.error || studio.error) return <ErrorState error={intercom.error || studio.error} retry={() => { intercom.reload(); studio.reload(); }} />;
  if (compact) return <Panel><h3>בדיקת תמונה, זהות וחיות</h3>
    <p className="muted">צילום אבחוני בלבד. אינו מפעיל גישה ואינו משנה את תהליך הזיהוי הרגיל.</p>
    <button className="button secondary" disabled={testing || !camera} onClick={test}><ScanFace />{testing ? "בודק…" : "בדיקת תמונה עכשיו"}</button>
    {result && <div className="guidance" role="status"><b>{result.message}</b>{(result.guidance || []).map(item => <p key={item}>{item}</p>)}
      <span>גודל פנים: {result.best ? Math.round(result.best.face_px) : "—"} px · התאמה: {percent(result.best?.match_score)} · חיות: {result.liveness?.confirmed ? "אומתה" : "לא אומתה"}</span>
      {previewUrl && <img className="camera-check-capture" src={previewUrl} alt="התמונה שנבדקה" />}</div>}
  </Panel>;
  return <>
    <PageHeader eyebrow="כניסה" title="כניסה ואינטרקום" description="צילום עדכני ובדיקת זיהוי. הרשאות כניסה מנוהלות ב־Access1." />
    <Panel className="intercom-selector"><label>מצלמת אינטרקום<select value={camera} onChange={(e) => { setCamera(e.target.value); setResult(null); }}>{candidates.map((item) => <option value={item.camera} key={item.camera}>{item.camera}{item.mode === "intercom" ? " · מוגדרת כאינטרקום" : ""}</option>)}</select></label>{profile?.mode !== "intercom" && <button className="button secondary" onClick={markIntercom}><DoorOpen />הגדר מצלמה זו כאינטרקום</button>}<button className="button primary" disabled={!camera || testing} onClick={test}><ScanFace />{testing ? "מצלם ובודק מספר תמונות…" : "בדיקה חיה עכשיו"}</button></Panel>
    {camera && <div className="intercom-grid"><Panel className="intercom-preview"><div className="panel-heading"><div><span className="eyebrow">צילום עדכני</span><h2>{camera}</h2></div>{result?.preview_url && <button className="button secondary" onClick={() => setResult(null)}>חזרה לתמונה מתעדכנת</button>}</div>{result?.preview_url ? <div className="capture-preview" style={{aspectRatio: `${result.width} / ${result.height}`}}><img src={previewUrl} decoding="async" alt="צילום בדיקת אינטרקום" />{result.best && <span className={`face-box ${result.best.usable ? "good" : "bad"}`} style={{ left: `${result.best.box[0] / result.width * 100}%`, top: `${result.best.box[1] / result.height * 100}%`, width: `${(result.best.box[2] - result.best.box[0]) / result.width * 100}%`, height: `${(result.best.box[3] - result.best.box[1]) / result.height * 100}%` }}><b>{Math.round(result.best.face_px)}px</b></span>}</div> : <LiveFrame camera={camera} controls />}</Panel><Panel className="intercom-result"><div className="panel-heading"><div><span className="eyebrow">תוצאת בדיקה</span><h2>{result ? result.message : "מוכן לבדיקה"}</h2></div>{result && <Badge tone={result.state === "excellent" ? "success" : ["spoof", "no_face"].includes(result.state) ? "danger" : "warning"}>{result.state === "excellent" ? "מצוין" : result.state === "acceptable" ? "מתאים" : result.state === "spoof" ? "נחסם" : "אפשר לשפר"}</Badge>}</div>{result ? <><div className="metrics-grid compact"><Metric label="גודל פנים" value={result.best ? `${Math.round(result.best.face_px)}px` : "—"} note={`הסף: ${result.profile?.min_face_px || 0}px`} /><Metric label="התאמה" value={percent(result.best?.match_score)} tone="turquoise" /><Metric label="חיוּת" value={result.liveness?.confirmed ? "עברה" : result.liveness?.state === "spoof" ? "חשד לזיוף" : "לא אומתה"} tone={result.liveness?.confirmed ? "green" : "red"} /></div><div className="guidance"><h3>מה אפשר לשפר?</h3>{(result.guidance || []).map((item) => <div key={item}><Check />{item}</div>)}{!result.guidance?.length && <div><Check />התמונה ברורה ומתאימה לזיהוי</div>}</div><div className="safety-note"><LockKeyhole /><span><b>מדיניות פתיחה בטוחה</b>נדרש גורם שני בנוסף לפנים. חיוּת RGB מצמצמת זיופים אך אינה תחליף לחיישן עומק או IR.</span></div></> : <Empty icon={ScanFace} title="עמוד מול המצלמה" text="לחץ על “בדיקה חיה עכשיו”. המערכת תציג את התמונה, מסגרת הפנים, מספר הפיקסלים וציון ברור." />}</Panel></div>}
  </>;
}

export function LivenessPage({ session } = {}) {
  const canAdmin = hasPermission(session, '*');
  const canPreview = hasPermission(session, 'intercom');
  const data = useResource("liveness");
  const studio = useResource("cameras/studio");
  const toast = useToast();
  const setMode = async (camera, mode) => {
    const profile = studio.data?.cameras?.find((item) => item.camera === camera);
    if (!profile) return;
    try { await api(`cameras/${encodeURIComponent(camera)}/profile`, { method: "POST", body: JSON.stringify({ ...profile, min_face_px: Number(profile.min_face_px), night_min_face_px: Number(profile.night_min_face_px || profile.min_face_px), burst_frames: Number(profile.burst_frames || 3), liveness_mode: mode }) }); toast("רמת הגנת החיוּת נשמרה"); data.reload(); studio.reload(); }
    catch (error) { toast(error.message, "error"); }
  };
  if (data.loading || studio.loading) return <Loading />;
  if (data.error || studio.error) return <ErrorState error={data.error || studio.error} retry={() => { data.reload(); studio.reload(); }} />;
  const status = data.data?.status || {};
  return <>
    <PageHeader eyebrow="Anti-Spoofing" title="הגנה מזיוף" description="במצלמות כניסה קרובות מומלץ מצב חובה. במצלמות רחוקות התחל במצב מסייע כדי לא לחסום אנשים אמיתיים." />
    <div className="metrics-grid"><Metric icon={ShieldCheck} label="מודל חיוּת" value={status.model_available ? "מוכן" : "לא זמין"} note={status.enabled ? "הבדיקה פעילה" : "כבויה בהגדרות התוסף"} tone={status.model_available ? "green" : "red"} /><Metric icon={CircleDot} label="פריימים נדרשים" value={status.required_frames || 3} note="החלטה מתקבלת מרצף תמונות" tone="turquoise" /><Metric icon={AlertTriangle} label="נחסמו לאחרונה" value={data.data?.blocked?.length || 0} note="חשד לזיוף או חיוּת שלא אומתה" tone="amber" /></div>
    <div className="safety-banner"><AlertTriangle /><div><b>מגבלת אבטחה חשובה</b><p>מצלמת RGB רגילה יכולה לצמצם תמונות מודפסות ומסכים, אך אינה מבטיחה הגנה מפני מסכה תלת־ממדית או וידאו מתקדם. לפתיחת דלת השאר תמיד אימות נוסף.</p></div></div>
    <div className="protection-grid">{(data.data?.cameras || []).map((camera) => <Panel key={camera.camera}><div className="panel-heading"><div><span className="eyebrow">{camera.mode === "intercom" ? "אינטרקום" : "מצלמה"}</span><h2>{camera.camera}</h2></div><Badge tone={camera.liveness_mode === "required" ? "success" : camera.liveness_mode === "advisory" ? "warning" : "neutral"}>{camera.access1_door ? "חובה · דלת Access1" : camera.liveness_mode === "required" ? "חיוּת חובה" : camera.liveness_mode === "advisory" ? "בדיקה מסייעת" : camera.liveness_mode === "local_only" ? "זיהוי מקומי בלבד" : "כבוי"}</Badge></div>{canPreview && <LiveFrame camera={camera.camera} />}{canAdmin && <label>רמת הגנה<select value={camera.liveness_mode || "off"} disabled={Boolean(camera.access1_door)} onChange={(e) => setMode(camera.camera, e.target.value)}><option value="local_only">זיהוי מקומי בלבד — ללא חיוּת, כניסה או MQTT</option><option value="off">כבוי</option><option value="advisory">מסייעת — מציגה אזהרה בלבד</option><option value="required">חובה — חוסמת ללא הוכחת חיוּת</option></select></label>}</Panel>)}</div>
    <Panel><div className="panel-heading"><div><span className="eyebrow">היסטוריה</span><h2>ניסיונות שנחסמו</h2></div></div><div className="blocked-list">{(data.data?.blocked || []).map((event) => <div key={event.event_id}><Badge tone="danger">{event.status === "spoof_suspected" ? "חשד לתמונה" : "לא אומת"}</Badge><span><b>{event.camera}</b><small>{dateTime(event.start_ts || event.updated_ts)}</small></span><strong>{percent(event.liveness_score)}</strong></div>)}</div>{!data.data?.blocked?.length && <Empty icon={ShieldCheck} title="אין ניסיונות חשודים" text="לא נרשמו לאחרונה אירועים שנחסמו בגלל בדיקת חיוּת." />}</Panel>
  </>;
}

export function GuestsPage() {
  const guests = useResource("guests");
  const cameras = useResource("cameras/studio");
  const [open, setOpen] = useState(false);
  const toast = useToast();
  const revoke = async (id) => { try { await api(`guests/${id}/revoke`, { method: "POST" }); toast("גישת האורח בוטלה"); guests.reload(); } catch (error) { toast(error.message, "error"); } };
  if (guests.loading || cameras.loading) return <Loading />;
  if (guests.error || cameras.error) return <ErrorState error={guests.error || cameras.error} retry={() => { guests.reload(); cameras.reload(); }} />;
  return <>
    <PageHeader eyebrow="גישה זמנית" title="אורחים" description="פנים יוצרות זכאות בלבד. חיוּת וגורם שני נדרשים לפני אישור כניסה." actions={<button className="button primary" onClick={() => setOpen(true)}><UserPlus />אורח חדש</button>} />
    <div className="guest-grid">{(guests.data?.guests || []).map((guest) => <Panel key={guest.id}><div className="panel-heading"><div><span className="eyebrow">אורח זמני</span><h2>{guest.name}</h2></div><Badge tone={guest.status === "active" ? "success" : "neutral"}>{guest.status === "active" ? "פעיל" : guest.status === "used" ? "נוצל" : "בוטל"}</Badge></div><div className="guest-details"><span><b>בתוקף עד</b>{dateTime(guest.valid_until)}</span><span><b>כניסות נותרו</b>{guest.entries_left ?? guest.max_entries}</span><span><b>מצלמות</b>{guest.allowed_cameras?.join(", ") || "כל מצלמות הכניסה"}</span></div>{guest.status === "active" && <button className="button danger-ghost" onClick={() => revoke(guest.id)}>ביטול גישה</button>}</Panel>)}</div>
    {!guests.data?.guests?.length && <Empty icon={Users} title="אין אורחים פעילים" text="צור הרשאה זמנית עם תמונה, תוקף ומספר כניסות מוגבל." />}
    {open && <GuestEditor cameras={cameras.data?.cameras || []} onClose={() => setOpen(false)} onSaved={() => { setOpen(false); guests.reload(); }} />}
  </>;
}

function GuestEditor({ cameras, onClose, onSaved }) {
  const [form, setForm] = useState({ name: "", valid_from: new Date().toISOString().slice(0, 16), valid_until: new Date(Date.now() + 86400000).toISOString().slice(0, 16), max_entries: 1, cameras: [], file: null });
  const [saving, setSaving] = useState(false);
  const toast = useToast();
  const save = async (event) => {
    event.preventDefault(); setSaving(true);
    try { const body = new FormData(); body.append("file", form.file); const params = new URLSearchParams({ name: form.name, valid_from: String(new Date(form.valid_from).getTime() / 1000), valid_until: String(new Date(form.valid_until).getTime() / 1000), max_entries: String(form.max_entries), cameras: form.cameras.join(",") }); await api(`guests?${params}`, { method: "POST", body }); toast("האורח נוסף בהצלחה"); onSaved(); }
    catch (error) { toast(error.message, "error"); }
    finally { setSaving(false); }
  };
  return <Modal title="אורח חדש" subtitle="הרשאה מוגבלת בזמן ובמספר כניסות" onClose={onClose}><form className="editor-form" onSubmit={save}><label>שם האורח<input required value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} /></label><div className="settings-columns"><label>מתאריך<input required type="datetime-local" value={form.valid_from} onChange={(e) => setForm({ ...form, valid_from: e.target.value })} /></label><label>עד תאריך<input required type="datetime-local" value={form.valid_until} onChange={(e) => setForm({ ...form, valid_until: e.target.value })} /></label><label>מספר כניסות<input type="number" min="1" max="100" value={form.max_entries} onChange={(e) => setForm({ ...form, max_entries: e.target.value })} /></label></div><label>מצלמות מורשות<select multiple value={form.cameras} onChange={(e) => setForm({ ...form, cameras: [...e.target.selectedOptions].map((item) => item.value) })}>{cameras.map((camera) => <option value={camera.camera} key={camera.camera}>{camera.camera}</option>)}</select></label><label className="upload-zone"><UserPlus /><b>תמונה ברורה של האורח</b><span>פנים בודדות, חזיתיות ומוארות</span><input required type="file" accept="image/*" onChange={(e) => setForm({ ...form, file: e.target.files[0] })} /></label><div className="form-actions"><span /><button type="button" className="button secondary" onClick={onClose}>ביטול</button><button className="button primary" disabled={saving}>{saving ? "בודק ושומר…" : "יצירת הרשאה"}</button></div></form></Modal>;
}

import React from "react";
import { CheckCircle2, CircleAlert } from "lucide-react";
import { percent } from "../ui.jsx";

export const BLOCKERS = {
  frigate_unavailable: ["Frigate אינו זמין", "בדקו את החיבור או השתמשו במצלמה ישירה"],
  mqtt_needed: ["חסר חיבור MQTT להתעוררות Frigate", "הגדירו MQTT או בחרו FaceID מעיר"],
  direct_address_needed: ["חסרה כתובת RTSP", "שמרו כתובת פרטית בהגדרות המצלמה"],
  camera_disabled: ["המצלמה כבויה ב־Frigate", "ב־Frigate: cameras → {camera} → enabled: true"],
  person_not_tracked: ["Frigate לא עוקב אחרי person במצלמה זו", "ב־Frigate: cameras → {camera} → objects → track: כולל person"],
  snapshots_disabled: ["Snapshots כבויים ב־Frigate", "ב־Frigate: cameras → {camera} → snapshots → enabled: true"],
  no_restream: ["אין Restream ב־Frigate", "ב־Frigate: הוסיפו את {camera} תחת go2rtc → streams"],
  trust_off: ["FaceID לא קורא את הזרם: אמון ברשת המקומית כבוי", "השתמשו ב\"הגדרות של Frigate\" בבדיקת המצלמה וסמנו את האמון"],
  no_association: ["אין דרך לשייך פנים לאירוע", "אשרו את התמונה בבדיקת המצלמה, או הפעילו Snapshots ב־Frigate: cameras → {camera} → snapshots → enabled: true"],
};
const READY_NOTES = {
  snapshot_path: "עובד דרך תמונות Snapshot של Frigate (המסלול הישן והאיטי). \"הגדרות של Frigate\" מעבירות לזרם",
  anchor_only: "פנים משויכות לאירוע רק לפי תמונת האירוע של Frigate (איטי יותר). אשרו את התמונה בבדיקת המצלמה",
};
const LIVENESS = { required: "נדרשת", advisory: "מייעצת", off: "כבויה", local_only: "כבויה · זיהוי מקומי בלבד" };
const PATHS = { snapshots: "תמונות Snapshot", stream: "זרם וידאו", native: "זרם וידאו · FaceID מעיר" };
export const VIEW_RESULTS = {
  approved: "התמונה אושרה: התאמה לתיבת האדם של Frigate פעילה.",
  shape_mismatch: "התמונה לא אושרה: צורת הזרם שונה מגודל הזיהוי של Frigate. פנים ישויכו לפי תמונת האירוע בלבד.",
  probe_failed: "לא ניתן היה לבדוק את הזרם: התמונה לא אושרה. נסו \"בדיקת הזרם\" ו\"אשר מצלמה\".",
};
export const FINISH_BLOCKERS = {
  camera_not_ready: "המצלמה לא מוכנה (פרטים בבדיקת המצלמה)", walk_test_needed: "נדרשת בדיקת זיהוי שבה הפנים שויכו לאירוע",
  people_needed: "נדרש לפחות אדם אחד עם 3 תמונות ייחוס", no_camera: "אין מצלמה פעילה",
};
const WALK_REASONS = {
  local_network_trust_required: "אמון ברשת המקומית כבוי: FaceID לא קרא את הזרם",
  association_ambiguous: "הפנים לא שויכו לאירוע (אין תיבת Frigate מאושרת, ותמונת האירוע לא תאמה)",
  association_anchor_unavailable: "אין תמונת אירוע מ־Frigate לשיוך הפנים (Snapshots כבויים?)",
  anchor_rejected: "בתמונת האירוע של Frigate אין פנים ברורות לשיוך",
  no_usable_face: "לא נמצאו פנים ברורות: קטנות, מטושטשות או מופנות הצידה",
  overcrowded_frame: "יותר מדי פנים בתמונה", overlap_or_crossing: "שני אנשים חפפו או הצטלבו",
  face_track_changed: "הפנים התחלפו באמצע", evidence_expired: "לא נאספו 3 דגימות תוך 10 שניות",
  identity_unconfirmed: "הזהות לא אושרה: ציון מתחת לסף או קרוב מדי לאדם אחר",
  stream_not_ready: "הזרם לא היה זמין", reader_unavailable_capacity_or_source_conflict: "הזרם לא היה זמין",
  stream_generation_changed: "הזרם התחבר מחדש באמצע",
  box_event_competition: "אדם נוסף נכנס לאותה מצלמה: השיוך לפי תיבת Frigate התחיל מחדש",
  subject_withdrawn: "Frigate ביטל את זיהוי האדם",
};
const OUTCOMES = { unknown: "לא מזוהה", no_face: "לא זוהו פנים", liveness_unconfirmed: "אדם חי לא אומת",
  spoof_suspected: "חשד לזיוף", ambiguous: "לא חד־משמעי" };
const walkReason = reason => WALK_REASONS[reason] || (reason?.startsWith("liveness_") ? "אדם חי לא אומת" : reason);
const fix = (text, camera) => text.replaceAll("{camera}", camera);

/** 6.11.0: whether the camera can recognize as configured, and how to fix it. */
export function ReadinessLines({ item }) {
  if (!item) return null;
  const snapshot = item.path === "snapshots" && item.snapshot_input;
  return <div className="evidence-list">
    <small><b>{item.ready ? "✓ הגדרות הזיהוי תקינות" : "✗ נדרשת השלמת הגדרה"}</b> · {PATHS[item.path] || item.path}{item.restream && item.path !== "snapshots" ? ` (${item.restream})` : ""}{item.liveness_mode ? ` · בדיקת אדם חי: ${LIVENESS[item.liveness_mode] || item.liveness_mode}` : ""}</small>
    {item.blockers.map(code => <small key={code}>⚠ <b>{(BLOCKERS[code] || [code])[0]}</b>{BLOCKERS[code] ? ` · תיקון: ${fix(BLOCKERS[code][1], item.camera)}` : ""}</small>)}
    {item.notes.map(code => code === "snapshot_path" && snapshot
      ? <small key={code}>{snapshot.low_resolution === false ? "ℹ" : "⚠"} רזולוציית הגילוי ב־Frigate היא <bdi dir="ltr">{snapshot.width}×{snapshot.height}</bdi>. גודל הפנים המזערי לזיהוי הוא {snapshot.min_face_px} פיקסלים ביום ו־{snapshot.night_min_face_px} בלילה.
        {snapshot.minimum_pad_face_px && <> אימות חיות דורש לפחות {snapshot.minimum_pad_face_px} פיקסלים בצד הקצר של הפנים בתמונה המקורית.</>}
        {snapshot.low_resolution !== false && <> אם הפנים קטנות מדי, בדקו מקור גילוי חד יותר{item.restream && " שתואם לזווית וליחס התמונה של הזרם הראשי"}.</>}</small>
      : <small key={code}>ℹ {READY_NOTES[code] || code}</small>)}
  </div>;
}

export function WalkResults({ results }) {
  return <div className="camera-check-results">{results.slice().reverse().map(result => result.person ? <div key={result.event_id}>
    <CheckCircle2 /><span><b>{result.person}{Number.isFinite(result.score) ? ` · ${percent(result.score)}` : ""}</b>
      <small>{result.recognized_after_seconds != null ? `זוהה אחרי ${result.recognized_after_seconds} שניות · ` : ""}{result.liveness_confirmed ? "אדם חי אומת" : "אדם חי לא אומת"} · בקשה ל־Access1 לא נשלחה</small></span></div>
    : <div key={result.event_id}><CircleAlert /><span><b>{OUTCOMES[result.outcome] || "לא זוהה"}{result.score ? ` · ${percent(result.score)}` : ""}</b>
      <small>{[result.long_event && "האירוע ב־Frigate התחיל לפני יותר מ־30 ש׳: FaceID בודק רק את 30 השניות הראשונות של כל אירוע",
        result.reason && walkReason(result.reason),
        !result.reason && result.finish_reason === "local_network_trust_required" && walkReason(result.finish_reason),
        result.required ? `${result.samples || 0} מתוך ${result.required} דגימות` : null,
        result.finish_reason !== undefined && (result.matched ? "הפנים שויכו לאירוע" : "הפנים לא שויכו לאירוע")].filter(Boolean).join(" · ")}</small></span></div>)}</div>;
}


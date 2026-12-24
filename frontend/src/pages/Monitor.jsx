import React, { useEffect, useState } from "react";
import { ArrowLeft, Camera, Check, CircleAlert, Play, RefreshCw, ScanFace, Square } from "lucide-react";
import { assetUrl, query } from "../api.js";
import { useResource } from "../hooks.js";
import { ErrorState, Loading } from "../ui.jsx";
import { EntryReview } from "./EntryReview.jsx";
import { setupApi } from "./Setup.jsx";
import { WalkResults } from "./setupChecks.jsx";

const stages = {
  trigger_received:"תחילת מעקב", stream_ready:"הזרם מוכן", early_face_detected:"נמצאו פנים",
  association_anchor_ready:"נבחרה תמונת ייחוס למעקב", association_established:"הפנים שויכו למעקב",
  early_face_associated:"שיוך תמונה מוקדמת", identity_sample:"השוואת זהות", qualifying_sample:"דגימה התקבלה",
  sample_rejected:"דגימה נפסלה", recognition_complete:"הזיהוי הסתיים", face_track_rebound:"המעקב חודש",
  finished:"סיום מעקב", access1_submission:"בקשת כניסה נשלחה", access1_result:"תשובת בקרת כניסה",
  anchor_rejected:"תמונת הייחוס נפסלה", anchor_retry_scheduled:"ממתינים לתמונה טובה יותר",
  others_at_door:"אנשים נוספים בתמונה", evidence_reset:"איפוס דגימות המעקב",
  anchor_refresh_rejected:"תמונת העוגן נשמרה", association_anchor_refreshed:"תמונת העוגן עודכנה",
  reader_wait:"ממתינים לקורא הווידאו"
};
const reasons = {
  association_ambiguous:"יותר משיוך אפשרי אחד", face_track_changed:"המעקב עבר לפנים אחרות או נקטע",
  no_usable_face:"אין תמונת פנים מתאימה", stream_generation_changed:"הזרם התחלף",
  observation_expired:"חלון ההמתנה הסתיים", liveness_unconfirmed:"החיות טרם אומתה",
  recognized:"הזהות אושרה", unknown:"לא מזוהה", ambiguous:"אין התאמה ודאית", recognized_candidate:"נדרש אימות נוסף",
  event_ended:"האירוע הסתיים", transport_disconnected:"נותק החיבור", stream_not_ready:"ממתינים לזרם",
  strong:"איכות טובה", weak:"איכות נמוכה", anchor_weak:"תמונת עוגן חלשה", anchor_not_better:"אין שיפור באיכות",
  session_capacity:"מספר המעקבים הגיע למגבלה", association_established:"השיוך כבר נקבע",
  reader_unavailable_capacity_or_source_conflict:"אין קורא פנוי למקור הזה"
};
export function monitorRows(data, camera) {
  return [...(data?.active || []), ...(data?.recent || []).slice().reverse()].filter(e => e.camera === camera);
}

function Preview({ id, kind, active, title }) {
  const [version,setVersion] = useState(0);
  const [failed,setFailed] = useState(false);
  useEffect(()=>{
    if (!active) return;
    const timer=setInterval(()=>{if(!document.hidden){setVersion(v=>v+1);setFailed(false)}},1300);
    return ()=>clearInterval(timer);
  },[active]);
  return <figure><figcaption>{title}</figcaption>
    {failed ? <small>אין תמונה זמינה בשלב הזה</small> : <img alt={title} decoding="async" src={assetUrl(`api/acquisition-diagnostics/operational-preview/${encodeURIComponent(id)}/${kind}?v=${version}`)} onError={()=>setFailed(true)}/>}
  </figure>;
}

export function MonitorPage({navigate, session}) {
  const [requested, selectCamera]=useState("");
  const [pick,select]=useState("");
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState("");
  const walk=useResource("setup/walk-test",{poll:2000});
  const [preview,setPreview]=useState("");
  const monitor=useResource("acquisition-diagnostics/monitor?"+query({preview_camera:preview,preview_event:preview && pick}),{poll:1200});
  const test=walk.error?null:walk.data;
  const camera=requested || (test?.active && test.camera) || monitor.data?.active?.[0]?.camera ||
    monitor.data?.recent?.at(-1)?.camera || monitor.data?.streams?.[0] || monitor.data?.cameras?.[0] || "";
  useEffect(()=>{
    if (!requested && camera && !walk.loading && !monitor.loading) selectCamera(camera);
  },[requested,camera,walk.loading,monitor.loading]);
  const rows=monitorRows(monitor.data,camera);
  const current=pick ? rows.find(e=>e.event_id===pick) : rows[0];
  const active=Boolean(current && monitor.data?.active?.includes(current));
  const running=test?.active && test.camera===camera;
  const same=test?.camera===camera;
  const ready=Boolean(camera && !busy && !walk.error && !walk.loading && !monitor.error && (!test?.active || running));
  const changeCamera=c=>{selectCamera(c);select("");setPreview("");setError("")};
  const control=async()=>{
    if(!ready)return;
    setBusy(true); setError("");
    try{
      if(running)await setupApi("walk-test/stop",{camera,started_at:test.started_at});
      else await setupApi("walk-test",{camera,seconds:120});
      select("");
    }catch(e){setError(e.message)}
    finally {await walk.reload();setBusy(false)}
  };
  if(monitor.error)return <ErrorState error={monitor.error} retry={monitor.reload}/>;
  const names=[...new Set([...(monitor.data?.cameras||[]),test?.active&&test.camera,requested].filter(Boolean))];
  return <section className="fi-wall">
    <header className="fi-heading"><div><h1>בדיקות זיהוי</h1><span className="fi-state">{running?"בדיקת הליכה":"צפייה בלבד"}</span></div>
      <label><Camera/><select aria-label="מצלמה לבדיקה" value={camera} onChange={e=>changeCamera(e.target.value)}>{names.map(name=><option key={name}>{name}</option>)}</select></label></header>
    <div className="fi-pane fi-control">
      <div><h2>{running?`בדיקת הליכה · נותרו ${test.remaining_seconds ?? "—"} שניות`:"מעקב אחרי תהליך הזיהוי"}</h2>
        <p>{walk.error?"מצב בדיקת ההליכה אינו ידוע":running?"בקשות כניסה דרך FaceID ממצלמה זו מושהות עד לסיום הבדיקה.":test?.active?`כבר פועלת בדיקה במצלמה ${test.camera}`:"הכניסה נשארת במצב הרגיל בזמן צפייה. התחלת בדיקה תשהה בקשות כניסה ממצלמה זו למשך שתי דקות."}</p></div>
      <button type="button" className="button primary" disabled={!ready} onClick={control}>{running?<><Square/>סיום בדיקה</>:<><Play/>התחלת בדיקה</>}</button>
    </div>
    {error && <p role="alert">{error}</p>}
    {walk.error && <ErrorState error={walk.error} retry={walk.reload}/>}
    {same && test.results?.length>0 && <div className="fi-pane"><h2>תוצאות בדיקת ההליכה {running?"הנוכחית":"האחרונה"}</h2><WalkResults results={test.results}/></div>}
    {camera && monitor.data?.recordings && session?.data?.role==="admin" && !session.loading && !session.error && <EntryReview key={camera} camera={camera} session={session}/>}
    <div className="fi-profile fi-monitor">
      <div className="fi-pane">
        <div className="fi-line"><h2>מעקבים מהזרם</h2><button className="text-button" onClick={()=>{select("");monitor.reload()}}><RefreshCw/>למעקב האחרון</button></div>
        <button className="button secondary" disabled={!camera} aria-pressed={!!preview} onClick={()=>{selectCamera(camera);setPreview(preview?"":camera)}}><ScanFace/>{preview?"סגירת תצוגה":"הצגת מעקב פנים"}</button>
        {preview && <small>{pick?"התצוגה נעולה למעקב הנבחר":"התצוגה תעקוב אחרי האירוע הפעיל במצלמה"} · התמונות זמניות, עד שלוש דקות</small>}
        {monitor.loading ? <Loading/> : !rows.length ? <p>ממתינים למעקב מהמצלמה. היסטוריית המעקב המפורטת זמינה במצלמות עם זרם חי.</p> :
          <select value={current?.event_id||""} aria-label="מעקב" onChange={e=>select(e.target.value)}>
            {!current && <option value="">המעקב כבר אינו זמין</option>}
            {rows.map(e=><option key={e.event_id} value={e.event_id}>{monitor.data.active?.includes(e)?"פעיל":"הסתיים"} · {e.event_id}</option>)}
          </select>}
        {current && <>
          <div className="fi-line"><span>{active?"מעקב פעיל":"מעקב שהסתיים"} · {current.samples} דגימות</span></div>
          {preview===camera && <div className="fi-previews">{[["live","תמונת הקלט"],["associated","הפנים ששויכו למעקב"],["anchor","תמונת העוגן"]].map(([kind,title])=><Preview key={current.event_id+kind+active} id={current.event_id} title={title} kind={kind} active={active}/>)}</div>}
          <details><summary>פרטי המנוע</summary><p dir="ltr">{current.active_backend} · {current.native_device} · {current.source}</p></details>
        </>}
      </div>
      <div className="fi-pane"><div className="fi-line"><h2>שלבי הזיהוי</h2><span>זמן מתחילת המעקב</span></div>
        {!current ? <p>עם קבלת אירוע יופיעו כאן השלבים וזמני התגובה.</p> : <>
          <div className="fi-outcome">{reasons[current.identity_state] || (active?"טרם התקבלה החלטה":"אין זהות מאושרת")} · {current.access_submitted?"נשלחה בקשת כניסה":"לא נשלחה בקשת כניסה"}</div>
          <ol className="fi-trace">{(current.timeline || []).map((s,i)=><li key={i}>
            {s.stage==="evidence_reset"||s.stage.includes("reject")?<CircleAlert/>:<Check/>}
            <div>{stages[s.stage]||s.stage}{s.reason && s.reason!==s.stage && <small>{reasons[s.reason]||s.reason}</small>}</div>
            <time>{Math.round(s.elapsed_ms)} מ״ש</time></li>)}</ol>
        </>}
      </div>
    </div>
    <div className="fi-line"><a href={assetUrl("acquisition-diagnostics")} target="_blank" rel="noopener noreferrer">הקלטה ואבחון מתקדם</a>
      <button className="text-button" onClick={()=>navigate("calibration")}>לכיול דיוק<ArrowLeft/></button></div>
  </section>;
}

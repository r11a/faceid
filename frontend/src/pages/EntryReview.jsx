import React, { useState } from "react";
import { ChevronDown, ChevronLeft, ChevronRight, Film, Plus, RefreshCw, X } from "lucide-react";
import { api, assetUrl, query } from "../api.js";
import { useResource } from "../hooks.js";
import { dateTime, decision, ErrorState, Loading } from "../ui.jsx";
import { EventModal } from "./Daily.jsx";

const entries = {
  correct: "כניסה · זיהוי נכון", missed: "כניסה · אדם מוכר שלא זוהה",
  wrong: "כניסה · שם שגוי", unknown: "כניסה · אדם לא מוכר ללא זיהוי",
};
const outcomes = { ...entries, exit: "יציאה או שהייה", duplicate: "אותו מעבר שכבר נספר", unclear: "אי אפשר לקבוע" };
const clock = new Intl.DateTimeFormat("he-IL", { hour:"2-digit", minute:"2-digit", second:"2-digit", hourCycle:"h23" });
const time = ts => clock.format(ts * 1000);
const positive = m => m.status === "recognized" && !!m.person;
const localMinute = () => {
  const now = new Date();
  return new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0,16);
};

function ClipReview({ row, camera, reload, adjacent, openAdjacent, session }) {
  const [labels, setLabels] = useState([row.label || "", ...(row.extra_labels || [])]);
  const [unavailable, setUnavailable] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [detail, setDetail] = useState("");
  const path = "entry-review/" + encodeURIComponent(row.id);
  const suffix = "?" + query({ camera });
  const matches = row.matches || [];
  const allowed = value => !["correct","wrong"].includes(value) || matches.some(positive);
  const unchanged = labels[0] === row.label && JSON.stringify(labels.slice(1)) === JSON.stringify(row.extra_labels || []);
  const change = (i, value) => setLabels(prev => i === 0 && !entries[value] ? [value] : prev.map((item,j)=>j === i ? value : item));
  const save = async (label, extra_labels) => {
    if (saving) return;
    setSaving(true);
    setError("");
    try {
      await api(path + suffix, {
        method:"POST", headers:{"X-FaceID-Setup":"1"}, body:JSON.stringify({ label, extra_labels }),
      });
      await reload();
    } catch (e) { setError(e.message); }
    finally { setSaving(false); }
  };
  return <div className="fi-profile fi-record-clip">
    <div>
      <video aria-label="הקלטת Frigate" controls playsInline preload="none" src={assetUrl("api/" + path + "/clip" + suffix)} onError={()=>setUnavailable(true)}/>
      {unavailable ? <small role="alert">ההקלטה אינה זמינה. ייתכן שהקטע לא נשמר או שתקופת השמירה הסתיימה.</small>
        : !row.has_clip && <small>בלחיצה על הפעלה נבדוק אם נשמרה הקלטה מהמצלמה בשעה הזו.</small>}
      {row.coverage_seconds != null && row.coverage_seconds < 29 && <p role="status">הקלטה חלקית · נשמרו {Math.round(row.coverage_seconds)} מתוך 30 שניות</p>}
    </div>
    <div className="fi-record-form">
      <div>
        <h2>מה רואים בקטע?</h2>
        <p>אירועי FaceID מאותה מצלמה ושעה מוצגים להשוואה. יש לבדוק בווידאו מי נכנס בפועל.</p>
      </div>
      <div className="fi-record-matches">
        {matches.length ? matches.map(m=><button type="button" className="text-button" key={m.event_id} onClick={()=>setDetail(m.event_id)}>
          <time dir="ltr">{time(m.ts)}</time> <bdi>{positive(m) ? m.person : decision[m.status]?.[0] || "ללא זיהוי"}</bdi>
        </button>) : <small>אין אירוע FaceID מקביל</small>}
      </div>
      {row.matches_truncated && <small>רק חלק מאירועי FaceID מוצגים בקטע הזה.</small>}
      {adjacent.length > 0 && <div>
        <small>בקטע סמוך יש שם מאושר. אם המעבר חוצה את הגבול, בדקו את שני הקטעים וספרו אותו פעם אחת בקטע של האישור.</small>
        <div className="fi-line">{adjacent.map(item=>
          <button type="button" className="text-button" key={item.id} disabled={saving} onClick={()=>openAdjacent(item.id)}>
            {item.start_ts === row.end_ts ? "לקטע שאחרי" : "לקטע שלפני"} · <time dir="ltr">{time(item.start_ts)}</time>
          </button>)}</div>
      </div>}
      {detail && <EventModal eventId={detail} readOnly session={session} onClose={()=>setDetail("")}/>}
      {labels.map((value,i)=><div key={i} className="fi-record-choice">
        <select aria-label={"סיווג " + (i+1)} disabled={saving} value={value} onChange={e=>change(i,e.target.value)}>
          <option value="">בחירת תוצאה</option>
          {Object.entries(i ? entries : outcomes).map(([key,title])=>
            <option key={key} value={key} disabled={!allowed(key)}>{title}</option>)}
        </select>
        {i>0 && <button className="icon-button" aria-label={"הסרת אדם " + (i+1)} disabled={saving} onClick={()=>setLabels(labels.filter((_,j)=>i!==j))}><X/></button>}
      </div>)}
      {entries[labels[0]] && labels.length<10 && <button className="text-button" disabled={saving} onClick={()=>setLabels([...labels,""])}><Plus/>אדם נוסף באותו קטע</button>}
      <div className="fi-line">
        <button type="button" className="button primary" disabled={saving || unchanged || labels.some(v=>!v || !allowed(v))} onClick={()=>save(labels[0],labels.slice(1))}>{saving?"שומר…":unchanged?"הסיווג נשמר":"שמירת הסיווג"}</button>
        {row.label && <button className="text-button" disabled={saving} onClick={()=>save("clear",[])}>ביטול הסיווג</button>}
      </div>
      {error && <p role="alert">{error}</p>}
    </div>
  </div>;
}

function Sample({ resource, camera, session }) {
  const {data,error,loading,reload}=resource;
  const [picked, select] = useState("");
  const [missing, filter] = useState(false);
  if (error) return <ErrorState error={error} retry={reload}/>;
  if (loading || !data) return <Loading/>;
  const { events, summary, truncated } = data;
  const rows = missing ? events.filter(row=>!row.matches?.some(positive)) : events;
  const index = Math.max(0,rows.findIndex(row=>row.id === picked));
  const row = rows[index];
  // Keep strict per-slot evidence. A crossing may start before its
  // confirmation, including when the reviewer has hidden matched slots.
  const adjacent = row?.coverage_seconds != null && !row.matches?.some(positive)
    ? events.filter(item=>item.coverage_seconds != null &&
      (item.start_ts === row.end_ts || item.end_ts === row.start_ts) && item.matches?.some(positive))
    : [];
  return <>
    <div className="fi-record-counts" aria-live="polite">
      <span>כניסות שנמדדו <b>{summary.entries}</b></span>
      <span>זיהוי נכון <b>{summary.correct}</b></span>
      <span>החמצות <b>{summary.missed}</b></span>
      <span>שם שגוי <b>{summary.wrong}</b></span>
      <span>לא מוכרים <b>{summary.unknown}</b></span>
    </div>
    <small>הספירה מבוססת על סיווג ידני במקור ובטווח שנבחרו. קטע ללא זיהוי לא נספר אוטומטית כהחמצה. הסיווג משמש למדידה בלבד.</small>
    {truncated && <p role="status">מוצגים נתונים חלקיים. לבדיקת כל הקטעים יש לצמצם את טווח הזמן.</p>}
    {!events.length ? <p>אין קטעים לבדיקה בטווח הזה.</p> : <>
      <div className="fi-line">
        <span>נבדקו {summary.reviewed} מתוך {events.length} קטעים</span>
        <button className="text-button" aria-pressed={missing} onClick={()=>{filter(!missing);select("")}}>ללא שם מאושר · {summary.unmatched}</button>
      </div>
      {row ? <>
        <div className="fi-record-choice">
          <button className="icon-button" aria-label="קטע קודם" disabled={!index} onClick={()=>select(rows[index-1].id)}><ChevronRight/></button>
          <select aria-label="קטע לבדיקה" value={row.id} onChange={e=>select(e.target.value)}>
            {rows.map(item=><option key={item.id} value={item.id}>
              {time(item.start_ts)} – {time(item.end_ts)} · {item.label ? "נבדק" : "ממתין לבדיקה"}
            </option>)}
          </select>
          <button className="icon-button" aria-label="קטע הבא" disabled={index+1===rows.length} onClick={()=>select(rows[index+1].id)}><ChevronLeft/></button>
        </div>
        <ClipReview key={JSON.stringify([row.id,row.label,row.extra_labels])} row={row} camera={camera} reload={reload} session={session}
          adjacent={adjacent} openAdjacent={id=>{filter(false);select(id)}}/>
      </> : <p>בכל הקטעים נמצא שם מאושר.</p>}
    </>}
  </>;
}

function ReviewRange({ camera, session }) {
  const [source,setSource] = useState("events");
  const [until,setUntil] = useState(localMinute);
  const [before,apply] = useState(()=>Date.parse(until)/1000);
  const recordings = source==="recordings";
  const after = before - (source==="events" ? 21600 : 1800);
  const path = "entry-review?" + query({ camera,after,before,recordings });
  const resource = useResource(path);
  const submit = e => {
    e.preventDefault();
    const next = Date.parse(until)/1000;
    if (Number.isFinite(next)) next === before ? resource.reload() : apply(next);
  };
  return <>
    <form className="fi-record-range" onSubmit={submit}>
      <label>מקור הבדיקה<select aria-label="מקור הבדיקה" value={source} onChange={e=>setSource(e.target.value)}>
        <option value="events">אירועי אדם · 6 שעות</option>
        <option value="short">אירועי אדם · 30 דקות</option>
        <option value="recordings">הקלטות · 30 דקות</option>
      </select></label>
      <label>עד שעה<input type="datetime-local" dir="ltr" required max={localMinute()} value={until} onChange={e=>setUntil(e.target.value)}/></label>
      <button className="button secondary" type="submit"><RefreshCw/>הצגת הטווח</button>
      <small><bdi>{dateTime(after)}</bdi> – <bdi>{dateTime(before)}</bdi></small>
    </form>
    <p>{recordings ? "קטעים של 30 שניות, גם בלי אירוע ב־Frigate או ב־FaceID. יש לספור כל אדם פעם אחת בכל כניסה." : "מוצגים אירועי אדם מ־Frigate. כדי לחפש כניסות שלא יצרו אירוע, בחרו בהקלטות."}</p>
    <Sample key={path} resource={resource} camera={camera} session={session}/>
  </>;
}

export function EntryReview({ camera, session }) {
  const [open,setOpen] = useState(false);
  return <section className="fi-pane fi-record-review">
    <button className="fi-record-open" aria-expanded={open} onClick={()=>setOpen(!open)}>
      <Film/>בדיקת כניסות מהקלטות Frigate<ChevronDown/>
    </button>
    {open && <ReviewRange camera={camera} session={session}/>}
  </section>;
}

import React, { memo, useEffect, useState } from "react";
import { ArrowRight, Camera, ChevronLeft, ChevronRight, CircleHelp, Grid2X2, Grid3X3, ImageOff, Pause, Play, Route, ScanFace, UserRound, UserRoundX } from "lucide-react";
import { assetUrl, query } from "../api.js";
import { eventImageUrl, useImageRetry, useResource } from "../hooks.js";
import { eventTime } from "../home.js";
import { Empty, ErrorState, Loading } from "../ui.jsx";
import { hasPermission } from "../permissions.js";
import { EventModal } from "./Daily.jsx";

const time = new Intl.DateTimeFormat("he-IL", { timeStyle: "medium", hourCycle: "h23" });
const day = new Intl.DateTimeFormat("he-IL", { dateStyle: "medium" });
const dateOf = row => new Date(eventTime(row) * 1000);
const filters = [["", "הכול"], ["recognized", "זוהו"], ["unknown", "לא מזוהים"]];
const size = 24;

export function matchLabel(row) {
  if (!row.person) return "לא מזוהה";
  if (Number.isFinite(row.score)) return row.score.toFixed(2);
  return row.verified ? "אימות ידני" : "זוהה";
}
export function lastRoute(rows) {
  const stops = [];
  for (const row of rows) {
    if (stops.length && eventTime(stops[0]) - eventTime(row) > 300) break;
    stops.push(row);
    if (stops.length === 5) break;
  }
  return stops.reverse();
}
export function Shot({ row, full = false, first = false, tile = false }) {
  const image = useImageRetry(eventImageUrl(row, { thumbnail: !full, tile }));
  return image.failed ? <span className="fi-missing"><ImageOff />תמונה לא זמינה</span>
    : <img src={assetUrl(image.url)} decoding="async" alt="" loading={first || full ? "eager" : "lazy"} fetchPriority={first ? "high" : "auto"} onError={image.onError} />;
}
const Tile = memo(function Tile({ row, first, onView, onPerson }) {
  const when = dateOf(row);
  const known = Boolean(row.person);
  return <article className="fi-tile">
    <button className="fi-shot" onClick={() => onView(row)} aria-label={`פרטי אירוע · ${row.camera} · ${day.format(when)} ${time.format(when)}`}>
      <Shot row={row} first={first} tile />
      {row.visit_count > 1 && <span className="fi-visit-count">{row.visit_count} זיהויים</span>}
      <span className="fi-caption"><bdi>{row.camera}</bdi><time dir="ltr">{when.toDateString() === new Date().toDateString() ? "" : when.toLocaleDateString("he-IL", { day: "2-digit", month: "2-digit" })+" · "}{time.format(when)}</time></span>
    </button>
    {known ? <button className="fi-tag" onClick={() => onPerson(row)} title={`כל המעברים של ${row.person}`}>
      <bdi>{row.person}</bdi><span aria-label="ציון התאמה" dir="ltr">{matchLabel(row)}</span>
    </button> : <button className="fi-tag unknown" onClick={() => onView(row)}><UserRoundX />לא מזוהה</button>}
  </article>;
}, (a,b) => a.first === b.first && a.onView === b.onView && a.onPerson === b.onPerson &&
  ["event_id","camera","person","score","verified","start_ts","updated_ts","visit_count"].every(k=>a.row[k]===b.row[k]));

function PassageHistory({ initial, navigate, session, onView, onBack, waiting }) {
  const [page, setPage] = useState(0);
  const [chosen, setChosen] = useState(null);
  const [until] = useState(() => Math.max(Date.now()/1000, eventTime(initial)));
  const history = useResource("activity?" + query({wall: true, status: "recognized", person: initial.person, include_presence_updates: true, date_to: until, limit: size, offset: page * size}));
  const directory = useResource("users?compact=true", {enabled:hasPermission(session,"users")});
  const matches = (directory.data?.users || []).filter(p => p.name === initial.person);
  const profile = matches.length === 1 ? matches[0] : null;
  const events = (history.data?.events || []).filter(e => e.person === initial.person);
  const selected = events.find(e => e.event_id === chosen) || events[0];
  const route = page === 0 ? lastRoute(events) : [];
  function turn(delta) { setChosen(null); setPage(p => p + delta); }
  return <section className="fi-wall">
    <header className="fi-heading"><div className="fi-person-title">{selected ? <span className="fi-thumb"><Shot key={selected.event_id} row={selected}/></span> : <UserRound />}<div><h1><bdi>{initial.person}</bdi></h1><small>מעברים מאושרים לפי שם · {profile?.count != null ? profile.count + " תמונות ייחוס" : "כל המצלמות"}</small></div></div>
      <button className="button primary" onClick={onBack}><ArrowRight />חזרה לחי{waiting ? ` · ${waiting}+` : ""}</button></header>
    {history.error ? <ErrorState error={history.error} retry={history.reload}/> : history.loading ? <Loading /> : <>
      {route.length > 1 && <div className="fi-route"><strong><Route />רצף אחרון</strong>{route.map((e,i) => <button key={e.event_id} aria-pressed={selected?.event_id === e.event_id} onClick={()=>setChosen(e.event_id)}><b>{i+1}</b><bdi>{e.camera}</bdi><time dir="ltr">{time.format(dateOf(e))}</time></button>)}</div>}
      <div className="fi-profile">
        <div className="fi-pane">{selected ? <>
          <div className="fi-line"><h2><bdi>{selected.camera}</bdi></h2><time>{day.format(dateOf(selected))} · {time.format(dateOf(selected))}</time></div>
          <button className="fi-full" aria-label="צפייה באירוע" onClick={()=>onView(selected)}><Shot key={selected.event_id} row={selected} full /></button>
          <div className="fi-line"><span>{Number.isFinite(selected.score) ? "ציון התאמה · " : ""}<bdi>{matchLabel(selected)}</bdi></span><button className="text-button" onClick={()=>onView(selected)}>פרטי האירוע <ChevronLeft /></button></div>
        </> : <p>לא נמצאו מעברים מאושרים בעמוד זה.</p>}
          {profile && <button className="button secondary" onClick={()=>navigate("people?"+query({profile:profile.slug}))}><UserRound />כרטיס אדם מלא</button>}
          {matches.length>1 && <p>יש כמה אנשים בשם הזה. היסטוריית השמות משותפת ואין שיוך ודאי לפרופיל יחיד.</p>}
        </div>
        <div className="fi-pane"><div className="fi-line"><h2>היסטוריית מעברים</h2><span>{events.length} בעמוד {page+1}</span></div>
          <div className="fi-history">{events.map((e,i) => <React.Fragment key={e.event_id}>
            {(!i || dateOf(e).toDateString() !== dateOf(events[i-1]).toDateString()) && <div className="fi-day">{day.format(dateOf(e))}</div>}
            <button aria-pressed={e.event_id===selected?.event_id} onClick={()=>setChosen(e.event_id)}><span className="fi-thumb"><Shot row={e}/></span><bdi>{e.camera}</bdi><time dir="ltr">{time.format(dateOf(e))}</time><span>{matchLabel(e)}</span></button>
          </React.Fragment>)}</div>
          {(page>0 || history.data?.more) && <div className="fi-line"><button className="button secondary" disabled={!page} onClick={()=>turn(-1)}><ChevronRight/>הקודם</button><button className="button secondary" disabled={!history.data?.more} onClick={()=>turn(1)}>הבא<ChevronLeft/></button></div>}
        </div>
      </div>
    </>}
  </section>;
}

export function LiveGallery({ session, navigate }) {
  const [camera, setCamera] = useState("");
  const [status, setStatus] = useState("");
  const [dense, setDense] = useState(false);
  const [paused, setPaused] = useState(null);
  const linked = new URLSearchParams(location.hash.split("?")[1]).get("person");
  const [person, setPerson] = useState(() => linked ? {person: linked} : null);
  const [event, setEvent] = useState(null);
  const [focused, setFocused] = useState(null);
  const feed = useResource("activity?" + query({wall:true, limit:dense?24:18, camera, status}), {realtime:true, poll:15000});
  const canEdit = hasPermission(session,"users");
  const directory = useResource("users", {enabled:!!event && canEdit && !person});
  const fresh = feed.data?.events || [];
  const rows = paused || focused || fresh;
  const waiting = paused && !person ? fresh.filter(x=>!paused.some(e=>e.event_id===x.event_id)).length : 0;
  const cameras = [...new Set([...(feed.data?.cameras || []), ...rows.map(r=>r.camera), camera].filter(Boolean))].sort();
  const resume = () => {setPaused(null);setPerson(null);setFocused(null)};
  const closeHistory = () => linked ? navigate("gallery") : resume();
  useEffect(()=>{
    const escape=e=>{ if(e.key==="Escape" && !event && person) closeHistory(); };
    window.addEventListener("keydown",escape);
    return ()=>window.removeEventListener("keydown",escape);
  },[person,event]);
  if (feed.error?.status===403 || feed.error?.status===401) return <ErrorState error={feed.error} retry={feed.reload}/>;
  return <>
    {person ? <PassageHistory initial={person} navigate={navigate} session={session} onBack={closeHistory} waiting={waiting} onView={setEvent}/> :
    <section className="fi-wall">
      <header className="fi-heading">
        <div><h1>זיהויים</h1><span className={feed.error || paused ? "fi-state held":"fi-state"} role="status">{feed.error?"אין עדכון":paused?"מושהה":feed.loading?"מתחבר":"חי"}</span></div>
        <div><button className="icon-button fi-density" aria-label="תצוגה צפופה" aria-pressed={dense} onClick={()=>{resume();setDense(!dense)}}>{dense?<Grid2X2/>:<Grid3X3/>}</button>
        <button className={paused?"button primary":"button secondary"} onClick={()=>paused?resume():setPaused(rows)}>{paused?<><Play/>חזרה לחי{waiting?` · ${waiting}+`:""}</>:<><Pause/>השהיה</>}</button></div>
      </header>
      <div className="fi-heading fi-filters"><div className="fi-segment">{filters.map(([key,label])=><button key={key} aria-pressed={status===key} onClick={()=>{resume();setStatus(key)}}>{label}</button>)}</div>
        <label><Camera/><select aria-label="מצלמה בגלריה" value={camera} onChange={e=>{resume();setCamera(e.target.value)}}><option value="">כל המצלמות</option>{cameras.map(c=><option key={c}>{c}</option>)}</select></label></div>
      {feed.error && <ErrorState error={feed.error} retry={feed.reload}/>}
      {feed.loading && !rows.length ? <Loading/> : !rows.length && !feed.error ? <Empty icon={ScanFace} title="אין עדיין זיהויים בתצוגה הזו" text="תמונות חדשות יופיעו כאן אוטומטית."/> :
        <div className={"fi-gallery"+(dense?" dense":"")} onFocus={e=>{if(e.target.matches(":focus-visible"))setFocused(rows)}} onBlur={e=>{if(!e.currentTarget.contains(e.relatedTarget))setFocused(null)}}>
          {rows.map((row,i)=><Tile key={row.event_id} row={row} first={!i} onView={setEvent} onPerson={setPerson}/>)}
        </div>}
      <div className="fi-line fi-foot"><span><CircleHelp/>לחיצה על שם מציגה את כל המעברים. המספר הוא ציון התאמה.</span><button className="text-button" onClick={()=>navigate("events")}>לכל הפעילות<ChevronLeft/></button></div>
    </section>}
    {event && <EventModal eventId={event.event_id} session={session} people={directory.data?.users || []} readOnly={!!person || !canEdit} onClose={()=>setEvent(null)} onChanged={()=>{setEvent(null);resume();feed.reload()}}/>}
  </>;
}

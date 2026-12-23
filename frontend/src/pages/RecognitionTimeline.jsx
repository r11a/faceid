import React, { useEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, CalendarDays, Camera, ChevronDown, ChevronLeft, ChevronRight, ChevronUp, History, Image, Minus, Play, Plus, RefreshCw, ScanFace, Video } from "lucide-react";
import { query } from "../api.js";
import { useResource } from "../hooks.js";
import { eventTime } from "../home.js";
import { EventVideo } from "../EventVideo.jsx";
import { Empty, ErrorState, Loading, Modal } from "../ui.jsx";
import { bands, dateKey, fetchDay, midnight, nearest, statusText, timeWindow, tone } from "./timeline.js";
import "./timeline.css";

const formats = [false,true].map(seconds=>new Intl.DateTimeFormat("he-IL",{
  hour:"2-digit",minute:"2-digit",second:seconds?"2-digit":undefined,hourCycle:"h23"
}));
const clock = (t,seconds=false)=>formats[+seconds].format(t*1000);
const scales = [[0,"יום"],[21600,"6 שעות"],[3600,"שעה"],[900,"15 דק׳"],[300,"5 דק׳"]];
const pageSize=20;

function Ruler({rows,index,windowRange,move,open}) {
  const [drag,setDrag]=useState(null);
  const rail=useRef(null);
  const [count,setCount]=useState(9);
  useEffect(()=>{
    if (!rail.current || !globalThis.ResizeObserver) return;
    const observer=new ResizeObserver(([entry])=>{
      const target=globalThis.matchMedia?.("(pointer: coarse)").matches ? 46 : 32;
      setCount(Math.max(1,Math.floor(entry.contentRect.height/target)));
    });
    observer.observe(rail.current);
    return ()=>observer.disconnect();
  },[]);
  const groups=useMemo(()=>bands(rows,windowRange,count),[rows,windowRange,count]);
  const {start,end}=windowRange;
  const t=drag ?? eventTime(rows[index]);
  const ratio=(t-start)/(end-start);
  const ticks=count>=12?12:6;
  const midnightEnd=end===midnight(dateKey(new Date(start*1000)),1)/1000;
  const commit=e=>{
    const time=Number(e.currentTarget.value);
    setDrag(null);
    move(nearest(rows,time));
  };
  function keyDown(e) {
    const to={ArrowUp:index-1,ArrowDown:index+1,ArrowLeft:index-1,ArrowRight:index+1,Home:0,End:rows.length-1}[e.key];
    if (to!=null) {e.preventDefault();setDrag(null);move(to)}
  }
  return <div className="ft-rail" ref={rail}>
    <div className="ft-track">
      {Array.from({length:ticks+1},(_,i)=>{
        const at=start+(end-start)*i/ticks;
        return <time aria-hidden="true" key={i} style={{top:i*100/ticks+"%",visibility:Math.abs(i/ticks-ratio)*count<0.65?"hidden":"visible"}}>{i===ticks && midnightEnd?"24:00":clock(at)}</time>;
      })}
      <span className="ft-cursor" style={{top:ratio*100+"%"}}>{clock(t,true)}</span>
      <input type="range" min={start} max={end-0.001} step="any" value={t} aria-label="גרירה לאורך ציר הזמן"
        aria-valuetext={clock(t,true)} aria-orientation="vertical" onKeyDown={keyDown}
        onInput={e=>setDrag(+e.currentTarget.value)} onPointerUp={commit} onPointerCancel={()=>setDrag(null)}
        onBlur={()=>setDrag(null)} onKeyUp={e=>{if(drag!=null)commit(e)}}/>
    </div>
    {groups.map(g=>{
      const first=eventTime(rows[g.first]), last=eventTime(rows[g.first+g.size-1]);
      const title=g.size>1?g.size+" אירועים · "+clock(first,true)+" – "+clock(last,true):clock(first,true)+" · "+statusText(rows[g.first]);
      return <button key={g.n} className="ft-marker" aria-label={title} title={title}
        aria-pressed={index>=g.first && index<g.first+g.size}
        style={{top:g.n*100/count+"%",height:100/count+"%"}} onClick={()=>g.size>1?open(g):move(g.first)}>
        <span>{g.size>1 && <b>{g.size}</b>}<span>{[...g.colors].map(c=><i key={c} className={"ft-dot "+c}/>)}</span></span>
      </button>;
    })}
  </div>;
}

function Rows({rows,offset,index,move,Shot,personal}) {
  return <div className="ft-rows">{rows.map((r,i)=>{
    const n=offset+i;
    return <div className="ft-row" key={r.event_id} data-current={n===index}>
      <button className="fi-thumb" onClick={()=>move(n,true)} aria-label={"נגן סרטון · "+r.camera+" "+clock(eventTime(r),true)}><Shot row={r}/><Play/></button>
      <div>{r.person && personal ? <button onClick={()=>personal(r)} title="ציר זמן אישי"><bdi>{r.person}</bdi></button> : <bdi>{r.person || "לא מזוהה"}</bdi>}
        <small><bdi>{r.camera}</bdi></small></div>
      <button className="ft-select" aria-pressed={n===index} onClick={()=>move(n)} title={statusText(r)}>
        <i className={"ft-dot "+tone(r)} aria-label={statusText(r)}/><time dir="ltr">{clock(eventTime(r),true)}</time>
      </button>
    </div>;
  })}</div>;
}

function Group({group,rows,move,index,Shot,personal,close}) {
  const [page,setPage]=useState(0);
  const start=group.first+pageSize*page, end=group.first+group.size;
  return <Modal title={group.size+" אירועים סמוכים"} onClose={close}
    subtitle={clock(eventTime(rows[group.first]),true)+" – "+clock(eventTime(rows[end-1]),true)}>
    {group.size>pageSize && <div className="fi-line">
      <button className="button secondary" disabled={!page} onClick={()=>setPage(page-1)}>הקודם</button>
      <span>{page+1} מתוך {Math.ceil(group.size/pageSize)}</span>
      <button className="button secondary" disabled={start+pageSize>=end} onClick={()=>setPage(page+1)}>הבא</button>
    </div>}
    <Rows rows={rows.slice(start,Math.min(end,start+pageSize))} offset={start} index={index} Shot={Shot} move={move} personal={personal}/>
  </Modal>;
}

function Browser({rows,day,Shot,Flag,initial,onView,personal,onSelect}) {
  const [selection,setSelection]=useState(initial?.event_id || rows.at(-1).event_id);
  const [zoom,setZoom]=useState(0);
  const [video,setVideo]=useState(false);
  const [group,setGroup]=useState(null);
  const index=useMemo(()=>{
    const found=rows.findIndex(r=>r.event_id===selection);
    return found>=0?found:rows.length-1;
  },[rows,selection]);
  const row=rows[index], t=eventTime(row);
  const [anchor,setAnchor]=useState(t);
  const windowRange=useMemo(()=>{
    const range=timeWindow(day,scales[zoom][0],anchor);
    return t<range.start || t>=range.end ? timeWindow(day,scales[zoom][0],t) : range;
  },[day,zoom,anchor,t]);
  function move(i,play=false) {
    const r=rows[i];
    if (!r) return;
    setGroup(null);setVideo(play);setSelection(r.event_id);onSelect(r);
    const time=eventTime(r);
    if (time<windowRange.start || time>=windowRange.end) setAnchor(time);
  }
  function resize(level) {setAnchor(t);setZoom(level)}
  function details(assign=false) {setVideo(false);onView(row,assign)}
  const offset=Math.max(0,Math.min(index-3,rows.length-7));
  return <div className="ft-layout">
    <section className="ft-panel ft-log">
      <div className="fi-line ft-loghead"><strong>{rows.length.toLocaleString()} אירועים</strong>
        <div className="ft-zoom">
          <button aria-label="הקטנת הציר" disabled={!zoom} onClick={()=>resize(zoom-1)}><Minus/></button>
          <select value={zoom} onChange={e=>resize(+e.target.value)} aria-label="טווח ציר הזמן">{scales.map(([,label],i)=><option key={i} value={i}>{label}</option>)}</select>
          <button aria-label="הגדלת הציר" disabled={zoom===scales.length-1} onClick={()=>resize(zoom+1)}><Plus/></button>
        </div>
      </div>
      <Ruler rows={rows} index={index} windowRange={windowRange} move={move} open={g=>{setVideo(false);setGroup(g)}}/>
      <Rows rows={rows.slice(offset,offset+7)} offset={offset} index={index} Shot={Shot} move={move} personal={personal}/>
      <div className="ft-key"><i className="ft-dot known"/>זיהוי מאושר<i className="ft-dot unknown"/>לא מזוהה<i className="ft-dot blocked"/>חסום</div>
    </section>
    <section className="ft-panel ft-view">
      <div className="fi-line" aria-live="polite"><h2><bdi>{row.camera}</bdi></h2><time dir="ltr">{clock(t,true)}</time></div>
      {video && selection===row.event_id?<EventVideo eventId={row.event_id}/>:<div className="ft-stage">
        <button className="fi-shot" aria-label="נגן סרטון מהאירוע" onClick={()=>setVideo(true)}><Shot key={row.event_id} row={row} full/><Play/></button>
        <Flag row={row} onAssign={()=>details(true)} onPerson={personal}/>
      </div>}
      <div className="fi-line ft-actions"><div>
        <button className="button primary" onClick={()=>setVideo(!video)}>{video?<><Image/>תמונה</>:<><Video/>וידאו</>}</button>
        <button className="button secondary" onClick={()=>details()}>פרטי אירוע</button></div>
        <div><button className="icon-button" disabled={!index} aria-label="אירוע קודם" onClick={()=>move(index-1)}><ChevronUp/></button>
        <small dir="ltr">{index+1} / {rows.length}</small>
        <button className="icon-button" disabled={index===rows.length-1} aria-label="אירוע הבא" onClick={()=>move(index+1)}><ChevronDown/></button></div>
      </div>
      <div className="ft-state"><i className={"ft-dot "+tone(row)}/>{statusText(row)}{row.verified?" · אימות ידני":""}</div>
    </section>
    {group && <Group group={group} rows={rows} index={index} Shot={Shot} move={move} personal={personal} close={()=>setGroup(null)}/>}
  </div>;
}

export function RecognitionTimeline({initial,Shot,Flag,onView,onExit,onHistory,onPerson,revision}) {
  const today=dateKey(new Date());
  const [day,setDay]=useState(()=>initial.day || (eventTime(initial)?dateKey(new Date(eventTime(initial)*1000)):today));
  const [camera,setCamera]=useState(initial.filterCamera || "");
  const selected=useRef(initial);
  const path="activity?"+query({timeline:true,limit:500,date_from:midnight(day)/1000,date_to:midnight(day,1)/1000,person:initial.person,camera});
  const data=useResource(path,{fetchResource:fetchDay});
  const lastRevision=useRef(revision);
  useEffect(()=>{
    if (lastRevision.current!==revision) data.reload();
    lastRevision.current=revision;
  },[revision,data.reload]);
  const rows=data.data?.events || [];
  function personal(row) {onPerson(row,{...initial,day,filterCamera:camera,event_id:row.event_id})}
  const reload=data.reload;
  return <section className="fi-wall ft" aria-label="ציר זמן">
    <header className="fi-heading"><div><h1>{initial.person?<><bdi>{initial.person}</bdi> · ציר אישי</>:"ציר זמן"}</h1></div>
      <div>{initial.person && <button className="button secondary" onClick={onHistory}><History/>היסטוריית מעברים</button>}
      <button className="button secondary" onClick={onExit}><ArrowRight/>{initial.parent?"לציר הכללי":"לגלריה החיה"}</button></div></header>
    <div className="fi-heading ft-tools"><div className="ft-date">
      <button className="icon-button" aria-label="יום קודם" onClick={()=>setDay(dateKey(midnight(day,-1)))}><ChevronRight/></button>
      <label><CalendarDays/><b>{midnight(day).toLocaleDateString("he-IL",{weekday:"short",day:"numeric",month:"short",year:"numeric"})}</b>
        <input type="date" aria-label="בחירת תאריך" value={day} max={today}
          onClick={e=>{try{e.currentTarget.showPicker?.()}catch{/* Native picker remains available. */}}}
          onChange={e=>{if(e.target.value && e.target.validity.valid)setDay(e.target.value)}}/></label>
      <button className="icon-button" aria-label="יום הבא" disabled={day>=today} onClick={()=>setDay(dateKey(midnight(day,1)))}><ChevronLeft/></button>
      <button className="button secondary" disabled={day===today} onClick={()=>setDay(today)}>היום</button>
    </div><div><label><Camera/><select aria-label="מצלמה בציר הזמן" value={camera} onChange={e=>setCamera(e.target.value)}>
      <option value="">כל המצלמות</option>{[...new Set([...(data.data?.cameras||[]),camera])].filter(Boolean).map(c=><option key={c}>{c}</option>)}</select></label>
      <button className="icon-button" aria-label="רענון ציר הזמן" onClick={reload}><RefreshCw/></button>
    </div></div>
    {data.data?.unavailable && <small role="status">תוצאות בקרת הכניסה אינן זמינות כרגע</small>}
    {data.error?<ErrorState error={data.error} retry={reload}/>:data.loading?<Loading/>:!rows.length?
      <Empty icon={ScanFace} title="אין אירועים ביום שנבחר" text="אפשר לבחור תאריך אחר או להחליף מצלמה."/>:
      <Browser key={path+":"+revision} day={day} rows={rows} initial={selected.current} Shot={Shot} Flag={Flag} onSelect={r=>{selected.current=r}}
        onView={onView} personal={initial.person?null:personal}/>}
  </section>;
}

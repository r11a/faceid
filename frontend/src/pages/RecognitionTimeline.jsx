import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, CalendarDays, Camera, ChevronDown, ChevronLeft, ChevronRight, ChevronUp, History, Image, Layers, Minus, Play, Plus, RefreshCw, ScanFace, Video } from "lucide-react";
import { query } from "../api.js";
import { useResource } from "../hooks.js";
import { eventTime } from "../home.js";
import { EventVideo } from "../EventVideo.jsx";
import { Empty, ErrorState, Loading, Modal } from "../ui.jsx";
import { activityWindow, sequences, bands, dateKey, entryText, fetchDay, midnight, nearest, statusText, timeWindow, tone } from "./timeline.js";
import "./timeline.css";

const format = new Intl.DateTimeFormat("he-IL",{
  hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"
});
const clock = t=>format.format(t*1000);
const groupTime = (rows,group)=>clock(eventTime(rows[group.first]))+" – "+clock(eventTime(rows[group.first+group.size-1]));
const ranges = [[21600,"6 שעות"],[3600,"שעה"],[900,"15 דק׳"],[300,"5 דק׳"]];
const pageSize=20;

function Ruler({rows,index,windowRange,move}) {
  const [drag,setDrag]=useState(null);
  const rail=useRef(null);
  const [height,setHeight]=useState(480);
  useEffect(()=>{
    if (!rail.current || !globalThis.ResizeObserver) return;
    const observer=new ResizeObserver(([entry])=>setHeight(entry.contentRect.height));
    observer.observe(rail.current);
    return ()=>observer.disconnect();
  },[]);
  const count=Math.max(1,Math.floor(height/6));
  const density=useMemo(()=>bands(rows,windowRange,count),[rows,windowRange,count]);
  const peak=Math.max(1,...density.map(g=>g.size));
  const {start,end}=windowRange;
  const t=drag ?? eventTime(rows[index]);
  const ratio=(t-start)/(end-start);
  function commit(e) {
    const time=Number(e.currentTarget.value);
    setDrag(null);
    move(nearest(rows,time));
  }
  function keyDown(e) {
    const to={ArrowUp:index-1,ArrowDown:index+1,ArrowLeft:index-1,ArrowRight:index+1,Home:0,End:rows.length-1}[e.key];
    if (to!=null) {e.preventDefault();setDrag(null);move(to)}
  }
  return <div className="ft-rail" ref={rail}>
    <div className="ft-track">
      <div className="ft-wave" aria-hidden="true">{density.map(g=>
        <span key={g.n} style={{top:(g.n+.5)*100/count+"%",width:Math.round(12+88*g.size/peak)+"%"}}/>)}</div>
      <span className="ft-cursor" style={{top:ratio*100+"%"}}>{clock(t)}</span>
      <input type="range" min={start} max={end-0.001} step="any" value={t} aria-label="גרירה לאורך ציר הזמן"
        aria-valuetext={clock(t)} aria-orientation="vertical" onKeyDown={keyDown}
        onInput={e=>setDrag(+e.currentTarget.value)} onPointerUp={commit} onPointerCancel={()=>setDrag(null)}
        onBlur={()=>setDrag(null)} onKeyUp={e=>{if(drag!=null)commit(e)}}/>
    </div>
  </div>;
}

function EventRow({row:r,n,index,move,Shot,personal,group,open,rows}) {
  const grouped=group?.size>1;
  const when=clock(eventTime(r));
  const label=grouped?group.size+" אירועים · "+groupTime(rows,group):"";
  return <div className="ft-row" data-current={n===index}>
    <button className="ft-select" aria-pressed={n===index} onClick={()=>move(n)} aria-label={"בחירת אירוע · "+r.camera+" "+when}/>
    <button className="fi-thumb" onClick={()=>move(n,true)} aria-label={"נגן סרטון · "+r.camera+" "+when}><Shot row={r}/><Play/></button>
    <div className="ft-name">{r.person && personal ? <button onClick={()=>personal(r)} title="ציר זמן אישי"><bdi>{r.person}</bdi></button> : <bdi>{personal?"לא מזוהה":r.camera}</bdi>}
      <small>{personal && <bdi>{r.camera}</bdi>}{personal && <span>·</span>}<time dir="ltr">{when}</time></small></div>
    <div className="ft-when">
      {!grouped && <i className={"ft-dot "+tone(r)} aria-label={statusText(r)} title={statusText(r)}/>}
      {grouped && <button className="ft-marker" aria-label={label} title={label} onClick={()=>open(group)}><Layers/><b>{group.size}</b></button>}
    </div>
  </div>;
}

// Only the visible rows and a small overscan request thumbnails, even for a full day.
function EventList({rows,index,move,Shot,personal,open,windowRange}) {
  const list=useRef(null);
  const clicked=useRef(null);
  const groups=useMemo(()=>sequences(rows),[rows]);
  const active=useMemo(()=>groups.findIndex(g=>index>=g.first && index<g.first+g.size),[groups,index]);
  const [size,setSize]=useState({height:492,step:82});
  const [top,setTop]=useState(0);
  const {height,step}=size;
  useLayoutEffect(()=>{
    const el=list.current;
    if (!el || !globalThis.ResizeObserver) return;
    const observer=new ResizeObserver(()=>{
      const height=el.clientHeight;
      if (!height) return;
      const target=parseInt(getComputedStyle(el).getPropertyValue("--row-target"),10);
      const next={height,step:height/Math.max(1,Math.round(height/target))};
      setSize(old=>old.height===next.height && old.step===next.step ? old : next);
    });
    observer.observe(el);
    return ()=>observer.disconnect();
  },[]);
  useLayoutEffect(()=>{
    const el=list.current;
    if (!el) return;
    const {start,end}=windowRange;
    const ratio=(eventTime(rows[index])-start)/(end-start);
    const slot=Math.round((height/step-1)*ratio);
    // Keep a clicked row under the pointer. Scrubbing brings the new row near the time cursor.
    if (clicked.current!==index || active*step<el.scrollTop-1 || (active+1)*step>el.scrollTop+height+1)
      el.scrollTop=(active-slot)*step;
    clicked.current=null;
    setTop(el.scrollTop);
  },[active,step,height,index,rows,windowRange]);
  const offset=Math.max(0,Math.floor(top/step)-2);
  const visible=groups.slice(offset,offset+Math.ceil(height/step)+5);
  return <div className="ft-rows" ref={list} style={{"--row-step":step+"px"}} onScroll={e=>setTop(Math.floor(e.currentTarget.scrollTop/step)*step)}>
    <div style={{height:groups.length*step,paddingBlockStart:offset*step}}>
      {visible.map(g=>{
        const n=g===groups[active]?index:g.first;
        return <EventRow key={rows[g.first].event_id} row={rows[n]} n={n} index={index}
          move={(i,play)=>{if(i!==index)clicked.current=i;move(i,play)}}
          Shot={Shot} personal={personal} group={g} open={open} rows={rows}/>;
      })}
    </div>
  </div>;
}

function Group({group,rows,move,index,Shot,personal,close}) {
  const [page,setPage]=useState(0);
  const start=group.first+pageSize*page, end=group.first+group.size;
  return <Modal title={group.size+" אירועים סמוכים"} onClose={close}
    subtitle={groupTime(rows,group)}>
    {group.size>pageSize && <div className="fi-line">
      <button className="button secondary" disabled={!page} onClick={()=>setPage(page-1)}>הקודם</button>
      <span>{page+1} מתוך {Math.ceil(group.size/pageSize)}</span>
      <button className="button secondary" disabled={start+pageSize>=end} onClick={()=>setPage(page+1)}>הבא</button>
    </div>}
    <div className="ft-rows">{rows.slice(start,Math.min(end,start+pageSize)).map((row,i)=>
      <EventRow key={row.event_id} row={row} n={start+i} index={index} move={move} Shot={Shot} personal={personal}/>)}</div>
  </Modal>;
}

function Browser({rows,day,Shot,Flag,initial,onView,personal,onSelect}) {
  const [selection,setSelection]=useState(initial?.event_id || rows.at(-1).event_id);
  const activeSpan=useMemo(()=>activityWindow(rows,timeWindow(day,0)),[day,rows]);
  const scales=[[0,"יום"],[-1,"פעילות"],...ranges.filter(([s])=>s<activeSpan.end-activeSpan.start)];
  const [scale,setScale]=useState(-1);
  const level=scales.findIndex(([seconds])=>seconds===scale);
  const zoom=level<0?1:level;
  const [video,setVideo]=useState(false);
  const [group,setGroup]=useState(null);
  const index=useMemo(()=>{
    const found=rows.findIndex(r=>r.event_id===selection);
    return found>=0?found:rows.length-1;
  },[rows,selection]);
  const row=rows[index], t=eventTime(row);
  const [anchor,setAnchor]=useState(t);
  const windowRange=useMemo(()=>{
    if (scale===-1 || level<0) return activeSpan;
    const range=timeWindow(day,scale,anchor);
    return t<range.start || t>=range.end ? timeWindow(day,scale,t) : range;
  },[day,scale,level,activeSpan,anchor,t]);
  function move(i,play=false) {
    const r=rows[i];
    if (!r) return;
    setGroup(null);setVideo(play);setSelection(r.event_id);onSelect(r);
    const time=eventTime(r);
    if (time<windowRange.start || time>=windowRange.end) setAnchor(time);
  }
  function resize(level) {setAnchor(t);setScale(scales[level][0])}
  function details(assign=false) {setVideo(false);onView(row,assign)}
  return <div className="ft-layout">
    <section className="ft-panel ft-log">
      <div className="fi-line ft-loghead"><strong>{rows.length.toLocaleString()} אירועים</strong>
        <div className="ft-zoom">
          <button aria-label="הקטנת הציר" disabled={!zoom} onClick={()=>resize(zoom-1)}><Minus/></button>
          <select value={zoom} onChange={e=>resize(+e.target.value)} aria-label="טווח ציר הזמן">{scales.map(([,label],i)=><option key={i} value={i}>{label}</option>)}</select>
          <button aria-label="הגדלת הציר" disabled={zoom===scales.length-1} onClick={()=>resize(zoom+1)}><Plus/></button>
        </div>
      </div>
      <Ruler rows={rows} index={index} windowRange={windowRange} move={move}/>
      <EventList rows={rows} index={index} windowRange={windowRange} Shot={Shot} move={move} personal={personal} open={g=>{setVideo(false);setGroup(g)}}/>
    </section>
    <section className="ft-panel ft-view">
      <div className="fi-line ft-viewhead" aria-live="polite"><h2><Camera/><bdi>{row.camera}</bdi><time dir="ltr">{clock(t)}</time></h2>
        <div className="ft-state"><i className={"ft-dot "+tone(row)}/>{statusText(row)}{row.verified?" · אימות ידני":""}</div>
        {entryText(row) && <small className="ft-entry">{entryText(row)}</small>}
      </div>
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
    </section>
    {group && <Group group={group} rows={rows} index={index} Shot={Shot} move={move} personal={personal} close={()=>setGroup(null)}/>}
  </div>;
}

export function RecognitionTimeline({initial,Shot,Flag,onView,onExit,onHistory,onPerson,revision}) {
  const today=dateKey(new Date());
  useLayoutEffect(()=>{window.scrollTo?.(0,0)},[]);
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
    <header className="fi-heading ft-head"><div><h1>{initial.person?<><bdi>{initial.person}</bdi> · ציר אישי</>:"ציר זמן"}</h1></div>
      <div className="ft-back"><button className="icon-button" aria-label="רענון ציר הזמן" onClick={reload}><RefreshCw/></button>
      {initial.person && <button className="button secondary" aria-label="היסטוריית מעברים" onClick={onHistory}><History/><span>היסטוריית מעברים</span></button>}
      <button className="button secondary" aria-label={initial.parent?"לציר הכללי":"לגלריה החיה"} onClick={onExit}><ArrowRight/><span>{initial.parent?"לציר הכללי":"לגלריה החיה"}</span></button></div>
    <div className="fi-heading ft-tools"><div className="ft-date">
      <button className="icon-button" aria-label="יום קודם" onClick={()=>setDay(dateKey(midnight(day,-1)))}><ChevronRight/></button>
      <label><CalendarDays/><b>{midnight(day).toLocaleDateString("he-IL",{weekday:"short",day:"numeric",month:"short",year:"numeric"})}</b>
        <input type="date" aria-label="בחירת תאריך" value={day} max={today}
          onClick={e=>{try{e.currentTarget.showPicker?.()}catch{/* Native picker remains available. */}}}
          onChange={e=>{if(e.target.value && e.target.validity.valid)setDay(e.target.value)}}/></label>
      <button className="icon-button" aria-label="יום הבא" disabled={day>=today} onClick={()=>setDay(dateKey(midnight(day,1)))}><ChevronLeft/></button>
      <button className="button secondary" disabled={day===today} onClick={()=>setDay(today)}>היום</button>
    </div><div><label title={camera || "כל המצלמות"} data-filtered={!!camera}><Camera/><select aria-label="מצלמה בציר הזמן" value={camera} onChange={e=>setCamera(e.target.value)}>
      <option value="">כל המצלמות</option>{[...new Set([...(data.data?.cameras||[]),camera])].filter(Boolean).map(c=><option key={c}>{c}</option>)}</select></label>
    </div></div></header>
    {data.data?.unavailable && <small role="status">תוצאות בקרת הכניסה אינן זמינות כרגע</small>}
    {data.error?<ErrorState error={data.error} retry={reload}/>:data.loading?<Loading/>:!rows.length?
      <Empty icon={ScanFace} title="אין אירועים ביום שנבחר" text="אפשר לבחור תאריך אחר או להחליף מצלמה."/>:
      <Browser key={path+":"+revision} day={day} rows={rows} initial={selected.current} Shot={Shot} Flag={Flag} onSelect={r=>{selected.current=r}}
        onView={onView} personal={initial.person?null:personal}/>}
  </section>;
}

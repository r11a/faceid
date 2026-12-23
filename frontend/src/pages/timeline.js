import { api, query } from "../api.js";
import { eventTime } from "../home.js";

const pad = n => String(n).padStart(2,"0");
export const dateKey = d => [d.getFullYear(),pad(d.getMonth()+1),pad(d.getDate())].join("-");
export function midnight(key, delta=0) {
  const [y,m,d] = key.split("-").map(Number);
  return new Date(y,m-1,d+delta);
}
export function timeWindow(key, seconds, anchor) {
  const start = midnight(key)/1000, end = midnight(key,1)/1000;
  if (!seconds) return {start,end};
  const left = Math.min(end-seconds,Math.max(start,anchor-seconds/2));
  return {start:left,end:left+seconds};
}
export const tone = row => row.blocked ? "blocked" :
  ["entry_incomplete","pending"].includes(row.liveness_status) ? "unknown" : row.person ? "known" : "unknown";
export const statusText = row => ({
  spoof_suspected:"חסום · חשד להתחזות", liveness_unconfirmed:"חסום · חיות לא אומתה",
  access_denied:"חסום · בקשת כניסה נדחתה",
})[row.blocked] || (row.person ? "זהות זוהתה" : "לא מזוהה");

export function entryText(row) {
  if (row.liveness_status==="entry_incomplete") return "חיות לא אומתה · לא נשלחה בקשת כניסה";
  if (row.liveness_status==="pending" && !row.access_state) return "חיות טרם אומתה";
  const access = {
    pending:"ממתין לבקר", dispatched:"נשלחה פקודה", accepted:"הבקשה התקבלה",
    cancelled:"הבקשה בוטלה", expired:"פג תוקף הבקשה", failed:"הבקשה נכשלה",
    unconfirmed:"אין אישור מהבקר", expired_unconfirmed:"פג התוקף ללא אישור",
    relay_activated:"הבקר אישר הפעלת ממסר", completed:"הבקר דיווח על סיום"
  }[row.access_state];
  const physical = ["relay_activated","completed"].includes(row.access_state)
    ? row.door_open_confirmed===true ? "פתיחת הדלת אומתה" : "פתיחת הדלת לא אומתה" : "";
  return [row.access_state && row.liveness_status==="live" && "חיות אומתה", access, physical].filter(Boolean).join(" · ");
}

// Newest first from the server. The exact cursor preserves simultaneous events.
export async function fetchDay(path, options) {
  const rows=[], cameras=new Set();
  let cursor="", unavailable=false;
  while (true) {
    const page=await api(path+cursor,options);
    rows.push(...page.events);
    for (const camera of page.cameras || []) cameras.add(camera);
    unavailable ||= !!page.access_unavailable;
    if (!page.more) break;
    const last=page.events.at(-1);
    const next=last && "&"+query({before_ts:eventTime(last),before_id:last.event_id});
    if (!next || next===cursor) throw new Error("טעינת ציר הזמן נקטעה");
    cursor=next;
  }
  return {events:rows.reverse(),cameras:[...cameras].sort(),unavailable};
}

export function nearest(rows,t) {
  let a=0,b=rows.length;
  while (a<b) {
    const mid=(a+b)>>1;
    if (eventTime(rows[mid])<t) a=mid+1;
    else b=mid;
  }
  if (!a) return 0;
  return a===rows.length || t-eventTime(rows[a-1])<=eventTime(rows[a])-t ? a-1 : a;
}

// The overview is independent of the list. Sparse hours never absorb a
// neighbouring event just because the panel happens to be short.
export function activityWindow(rows,day) {
  const first=eventTime(rows[0]),last=eventTime(rows.at(-1));
  const duration=Math.min(day.end-day.start,Math.max(300,(last-first)*1.08));
  const start=Math.min(day.end-duration,Math.max(day.start,(last+first-duration)/2));
  return {start,end:start+duration};
}

export function sequences(rows) {
  const result=[];
  rows.forEach((row,i)=>{
    const group=result.at(-1),prev=rows[i-1];
    if (prev && row.camera===prev.camera && row.person===prev.person && row.blocked===prev.blocked
        && row.liveness_status===prev.liveness_status && row.access_state===prev.access_state
        && row.door_open_confirmed===prev.door_open_confirmed
        && eventTime(row)-eventTime(prev)<=45 && eventTime(row)-eventTime(rows[group.first])<=120) {
      group.size++;
    } else result.push({first:i,size:1});
  });
  return result;
}

export function bands(rows,{start,end},count) {
  const bins=new Map();
  rows.forEach(r=>{
    const time=eventTime(r);
    if (time<start || time>=end) return;
    const n=Math.floor((time-start)*count/(end-start));
    if (!bins.has(n)) bins.set(n,{n,size:0});
    const group=bins.get(n);
    group.size++;
  });
  return [...bins.values()];
}

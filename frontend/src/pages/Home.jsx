import React, { useEffect, useRef, useState } from "react";
import { Activity, ArrowLeft, Camera, ChevronLeft, ImageOff, List, Play, Search, SlidersHorizontal, UserPlus, UserRound, Users, X } from "lucide-react";
import { api, assetUrl, query } from "../api.js";
import { eventImageUrl, useImageRetry, useResource } from "../hooks.js";
import { ActionsMenu, FaceScore, Empty, ErrorState, Loading, Modal, dateTime, decision, relativeTime } from "../ui.jsx";
import { chronological, clipAfter, eventTime, identityForEvent, latestPeople, visitCount } from "../home.js";
import { PersonEditor } from "./Daily.jsx";
import { FaceExplorer } from "./Faces.jsx";
import { EventVideo } from "../EventVideo.jsx";
import { hasPermission } from "../permissions.js";

function Photo({ src, name = "פנים", className = "", eager = false, event }) {
  const image = useImageRetry(src);
  return <span className={`home-photo ${className}`}>{src && !image.failed ? <img src={assetUrl(image.url)} alt={name} decoding="async" loading={eager ? "eager" : "lazy"} fetchPriority={eager ? "high" : "low"} onError={image.onError} /> : <UserRound />}<FaceScore event={event} /></span>;
}

function EventRow({ event, people, selected, onSelect }) {
  const person = identityForEvent(event, people);
  const visit = visitCount(event);
  const name = person?.name || (event.ground_truth !== "__unknown__" && (event.ground_truth || (event.status === "recognized" && event.person))) || "לא מזוהה";
  return <button className={`desk-event-row ${person?.watchlist === "black" ? "blacklist-outline" : ""}`} aria-pressed={selected} onClick={() => onSelect(event)}>
    <Photo src={eventImageUrl(event, { thumbnail: true })} name="" /><span><strong>{name}</strong><small>{event.camera || "מצלמה לא ידועה"}</small><time>{dateTime(eventTime(event))}</time></span>{visit && <span className="home-event-count" title={visit.label} aria-label={visit.label}>×{visit.count}</span>}
  </button>;
}

function EvidencePhoto({ event, play }) {
  const image = useImageRetry(eventImageUrl(event));
  const [loadedUrl, setLoadedUrl] = useState(null);
  const currentUrl = useRef(image.url);
  currentUrl.current = image.url;
  const pending = Boolean(image.url && !image.failed && loadedUrl !== image.url);
  return <div className="desk-stage" aria-busy={pending}>
    {image.url && !image.failed ? <img key={image.url} src={assetUrl(image.url)} alt={`תמונת האירוע · ${event.camera || "מצלמה"}`} decoding="async" loading="eager" fetchPriority="high"
      onLoad={() => { if (currentUrl.current === image.url) setLoadedUrl(image.url); }}
      onError={() => { if (currentUrl.current === image.url) { setLoadedUrl(null); image.onError(); } }} /> :
      <div className="desk-missing"><ImageOff /><span>תמונת האירוע אינה זמינה</span></div>}
    {pending && <div className="desk-missing"><Loading text="טוען תמונה…" /></div>}
    <button className="desk-play" aria-label="נגן את קליפ האירוע" onClick={play}><Play /></button>
  </div>;
}

function useAppearances(selection, page, retry) {
  const sourceKey = JSON.stringify(selection?.source || null);
  const state = useResource(`faces/timeline?${query({ ...JSON.parse(sourceKey), order: "desc", limit: 60, offset: page * 60 })}`, {
    enabled: sourceKey !== "null", realtime: true, poll: 15000,
  });
  useEffect(() => { if (retry) state.reload(); }, [retry, state.reload]);
  return state;
}

export function ClipSequence({ events, people = [], selection, total = events.length, onFindSimilar }) {
  const [sequence, setSequence] = useState(null);
  const rows = sequence || chronological(events);
  const [selectedIndex, setIndex] = useState(null);
  const index = selectedIndex ?? rows.length - 1;
  const [playing, setPlaying] = useState(false);
  const [finished, setFinished] = useState(false);
  const [unavailable, setUnavailable] = useState(0);
  const current = rows[index];
  const route = useRef(null);
  useEffect(() => { route.current?.querySelector('[aria-current="step"]')?.scrollIntoView({ block: "nearest", inline: "nearest" }); }, [current?.event_id]);
  const start = nextIndex => {
    setSequence(rows); setIndex(nextIndex); setUnavailable(0); setFinished(false); setPlaying(true);
  };
  const advance = (failed = false) => {
    if (failed) setUnavailable(value => value + 1);
    const next = clipAfter(index, rows.length);
    if (next === null) { setPlaying(false); setFinished(true); }
    else setIndex(next);
  };
  if (!rows.length) return null;
  return <div className="home-sequence">
    <div className="home-sequence-main">
      <div className="home-video-stage">{playing ? <EventVideo eventId={current.event_id} nextEventId={rows[index + 1]?.event_id} onEnded={() => advance(false)} onUnavailable={() => advance(true)} className={identityForEvent(current, people)?.watchlist === "black" ? "blacklist-outline" : ""} /> : <>
        <Photo src={eventImageUrl(current)} name="תמונת האירוע" event={current} eager />
        <button className="button primary" onClick={() => start(finished ? 0 : index)}><Play />{finished ? "נגן שוב" : "נגן אירוע"}</button>
      </>}</div>
      <div className="home-video-caption"><b><Camera />{current.camera || "מצלמה לא ידועה"}</b><time>{dateTime(eventTime(current))}</time><span>{index + 1} / {rows.length}</span></div>
      {onFindSimilar && <button className="text-button home-sequence-search" onClick={() => onFindSimilar(current)}><Search />מצא דומה בציר זמן</button>}
      {unavailable > 0 && <p className="home-muted" role="status">{unavailable} קליפים לא זמינים — דולגו</p>}
      {finished && <p role="status">הרצף הסתיים</p>}
    </div>
    <aside className="home-sequence-sidebar" aria-label="רצף הופעות">
      {selection && <div className="home-person-summary"><Photo src={selection.photo} name={selection.name} /><div><b>{selection.name}</b>{!selection.person && <span className="home-muted">התאמות דומות · זהות לא מאומתת</span>}</div></div>}
      <div className="home-sequence-heading"><div><h3>רצף הופעות</h3><span className="home-muted">{rows.length} מתוך {total} · מהישן לחדש</span></div><button className="text-button" onClick={() => start(0)}><Play />נגן רצף</button></div>
      <ol ref={route} className="home-route">{rows.map((row, i) => <li key={row.event_id}><button className={i === index ? "active" : ""} aria-current={i === index ? "step" : undefined} onClick={() => start(i)}><Photo className="home-route-photo" src={eventImageUrl(row, { thumbnail: true })} event={row} name={`אירוע ${i + 1}`} /><span className="home-route-copy"><b>{row.camera || "מצלמה לא ידועה"}</b><time>{dateTime(eventTime(row))}</time></span><span className="home-route-number">{i + 1}</span><Play /></button></li>)}</ol>
    </aside>
  </div>;
}

function HistoryPages({ page, count, total, onChange }) {
  return <div className="home-history-pagination"><button className="text-button" disabled={(page + 1) * 60 >= total} onClick={() => onChange(page + 1)}>אירועים קודמים</button><span>{count ? `${page * 60 + 1}–${page * 60 + count} / ${total}` : "0"}</span><button className="text-button" disabled={!page} onClick={() => onChange(page - 1)}>אירועים חדשים יותר</button></div>;
}

export function DashboardPage({ navigate, health, session }) {
  const canPeople = hasPermission(session, 'users');
  const canReview = hasPermission(session, 'unknowns');
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [filters, setFilters] = useState({ q: "", person: "", status: "", watchlist: "", camera: "" });
  const [search, setSearch] = useState("");
  const [eventPage, setEventPage] = useState(0);
  const [timelineSource, setTimelineSource] = useState(null);
  useEffect(() => { const timer = setTimeout(() => { setSearch(filters.q); setEventPage(0); }, 250); return () => clearTimeout(timer); }, [filters.q]);
  const dashboardQuery = query({ ...filters, q: search, offset: eventPage ? eventPage * 60 : undefined });
  const dashboard = useResource(`dashboard${dashboardQuery ? `?${dashboardQuery}` : ""}`, { poll: 15000, realtime: true });
  const lastDashboard = useRef(null);
  if (dashboard.data) lastDashboard.current = dashboard.data;
  const dashboardData = dashboard.data || lastDashboard.current;
  const [selection, setSelection] = useState(null);
  const [page, setPage] = useState(0);
  const [retry, setRetry] = useState(0);
  const [editor, setEditor] = useState(false);
  const [picker, setPicker] = useState(false);
  const [details, setDetails] = useState(false);
  const [focusId, setFocusId] = useState(null);
  const [playingId, setPlayingId] = useState(null);
  const [queueTab, setQueueTab] = useState("events");
  const [mobilePane, setMobilePane] = useState("evidence");
  const [candidates, setCandidates] = useState(null);
  const [resolving, setResolving] = useState(false);
  const [selectionError, setSelectionError] = useState(null);
  const request = useRef(null);
  const appearances = useAppearances(canPeople ? selection : null, page, retry);
  useEffect(() => { if (!canPeople) { request.current?.abort(); setSelection(null); setDetails(false); setEditor(false); setPicker(false); setTimelineSource(null); } }, [canPeople]);
  useEffect(() => () => request.current?.abort(), []);
  const select = value => {
    request.current?.abort(); setResolving(false); setSelectionError(null); setCandidates(null);
    setSelection(value); setPage(0); setDetails(false);
  };
  const changeFilter = (key, value) => { setFilters(current => ({ ...current, [key]: value })); setEventPage(0); select(null); };
  const filtersActive = Object.values(filters).some(Boolean);
  const people = latestPeople(dashboardData?.people || []);
  const selectPerson = person => { if (!canPeople) return; setQueueTab("events"); setMobilePane("evidence"); select({ name: person.name, photo: person.photo, person, source: { person: person.slug } }); setDetails(true); };
  const inspectAppearances = async event => {
    if (!canPeople) return;
    const show = value => { select(value); setPlayingId(null); setDetails(true); };
    if (selection) { setPlayingId(null); setDetails(true); return; }
    const person = identityForEvent(event, people);
    if (person) { show({ name: person.name, photo: person.photo, person, source: { person: person.slug } }); return; }
    const choice = { name: "לא מזוהה", photo: eventImageUrl(event), source: { event_id: event.event_id } };
    if (event.sample_id) { show({ ...choice, source: { sample_id: event.sample_id } }); return; }
    request.current?.abort();
    const controller = new AbortController(); request.current = controller;
    setResolving(true); setSelectionError(null);
    try {
      const data = await api(`faces/event/${encodeURIComponent(event.event_id)}`, { signal: controller.signal });
      if (controller.signal.aborted) return;
      if (data.samples.length > 1) { setCandidates(data.samples); return; }
      show(data.samples.length ? { ...choice, source: { sample_id: data.samples[0].sample_id } } : choice);
    } catch (error) { if (!controller.signal.aborted) setSelectionError(error); }
    finally { if (!controller.signal.aborted) setResolving(false); }
  };
  function focusEvent(event) {
    request.current?.abort(); setResolving(false); setSelectionError(null); setCandidates(null);
    setFocusId(event.event_id); setPlayingId(null); setMobilePane("evidence");
  }
  const rows = chronological(selection ? appearances.data?.events || [] : dashboard.data?.recent || []);
  const currentSource = JSON.stringify(selection?.source);
  const loading = selection && appearances.loading;
  const error = selection ? appearances.error : null;
  const summary = dashboardData?.summary;
  const selected = rows.find(event => event.event_id === focusId) || rows.at(-1);
  const identity = selected && identityForEvent(selected, people);
  const evidenceName = selection?.name || identity?.name || (selected?.ground_truth !== "__unknown__" && (selected?.ground_truth || (selected?.status === "recognized" && selected.person))) || "לא מזוהה";
  const listPending = Boolean(loading || dashboard.loading);
  const context = health?.error ? "מצב החיבורים אינו זמין" : health?.data?.mqtt?.configured !== false && health?.data?.mqtt?.connected === false ? "אין חיבור ל־MQTT" : null;
  if (dashboard.loading && !dashboardData) return <Loading />;
  if (dashboard.error) return <ErrorState error={dashboard.error} retry={dashboard.reload} />;
  return <div className="recognition-desk" data-mobile-pane={mobilePane}>
    <aside className="desk-queue" aria-label="תור הפעילות">
      <div className="desk-queue-heading"><h1>מבט כללי</h1><button className="icon-button" aria-label="סינון אירועים" aria-expanded={filtersOpen} aria-controls="home-event-filters" onClick={() => { setQueueTab("events"); setFiltersOpen(value => !value); }}><SlidersHorizontal /></button></div>
      <nav className="desk-tabs" aria-label="תוכן התור"><button aria-pressed={queueTab === "events" || !canPeople} onClick={() => setQueueTab("events")}>אירועים</button>{canPeople && <button aria-pressed={queueTab === "people"} onClick={() => setQueueTab("people")}>אנשים</button>}</nav>
      {queueTab === "events" || !canPeople ? <>
      {filtersOpen && <div id="home-event-filters" className="home-event-filters">
        <label>שם<input type="search" value={filters.q} placeholder="חיפוש שם" onChange={e => changeFilter("q", e.target.value)} /></label>
        <label>אנשים<select value={filters.person} onChange={e => changeFilter("person", e.target.value)}><option value="">כולם</option>{people.map(person => <option key={person.slug} value={person.name}>{person.name}</option>)}</select></label>
        <label>זיהוי<select value={filters.status} onChange={e => changeFilter("status", e.target.value)}><option value="">הכול</option><option value="recognized">מזוהה</option><option value="unknown">לא מזוהה</option></select></label>
        <label>רשימה<select value={filters.watchlist} onChange={e => changeFilter("watchlist", e.target.value)}><option value="">הכול</option><option value="black">רשימה שחורה</option><option value="white">רשימה לבנה</option></select></label>
        <label>מצלמה<select value={filters.camera} onChange={e => changeFilter("camera", e.target.value)}><option value="">כל המצלמות</option>{(dashboardData?.cameras || []).map(camera => <option key={camera} value={camera}>{camera}</option>)}</select></label>
        {filtersActive && <button className="icon-button" aria-label="נקה סינון" onClick={() => { setFilters({ q: "", person: "", status: "", watchlist: "", camera: "" }); setSearch(""); setEventPage(0); }}><X /></button>}
      </div>}
        {selection && <button className="desk-clear" onClick={() => { select(null); setFocusId(null); }}><X />{selection.name} · הצג את כולם</button>}
        <div className="desk-queue-list" role="region" aria-label="אירועים">
          {listPending ? <Loading /> : error ? <ErrorState error={error} retry={appearances.reload} /> : rows.length ? [...rows].reverse().map(event => <EventRow key={event.event_id} event={event} people={people} selected={event.event_id === selected?.event_id} onSelect={focusEvent} />) : <p className="desk-list-empty">{filtersActive || selection ? "לא נמצאו אירועים מתאימים" : "אין אירועים עדיין"}</p>}
        </div>
        {(selection ? appearances.data?.total : dashboard.data?.recent_total) > 60 && <HistoryPages page={selection ? page : eventPage} count={rows.length} total={selection ? appearances.data.total : dashboard.data.recent_total} onChange={selection ? setPage : setEventPage} />}
        <button className="desk-queue-link" onClick={() => navigate("events")}><Activity />כל האירועים <ChevronLeft /></button>
      </> : <>
        <div className="desk-queue-list" aria-label="מיקומים אחרונים">{people.map(person =>
          <button className={`desk-person-row ${person.watchlist === "black" ? "blacklist-outline" : ""}`} key={person.slug} onClick={() => selectPerson(person)}>
            <Photo src={person.photo} name="" /><span><strong>{person.name}</strong><small>{person.last_camera || "טרם נראה"}</small><time>{relativeTime(person.last_seen)}</time></span>
          </button>)}{!people.length && <p className="desk-list-empty">עדיין אין אנשים בגלריה</p>}</div>
        <button className="desk-queue-link" onClick={() => navigate("people")}><Users />כל האנשים <ChevronLeft /></button>
      </>}
    </aside>
    <section className="desk-evidence" aria-label="פרטי האירוע הנבחר">
      <header className="desk-evidence-header">
        <button className="desk-queue-toggle button secondary" onClick={() => setMobilePane("queue")}><List />תור פעילות</button>
        <div className="desk-evidence-title">{selected ? <><Camera /><h2>{selected.camera || "מצלמה לא ידועה"}</h2><span>{evidenceName}</span></> : <h2>תמונת האירוע</h2>}</div>
        {canPeople && <ActionsMenu label="פעולות במבט הכללי"><button onClick={() => setEditor(true)}><UserPlus />הוסף אדם</button>{canReview && <button onClick={() => setPicker(true)}><Search />פנים לא מזוהות</button>}</ActionsMenu>}
      </header>
      {context && <div className="home-attention" role="status"><span>{context}</span>{hasPermission(session, 'health-center') && <button className="text-button" onClick={() => navigate("health")}>בדיקת חיבורים <ArrowLeft /></button>}</div>}
      {listPending ? <Loading /> : error ? <ErrorState error={error} retry={appearances.reload} /> : selected ? <>
        <div className="desk-media">{playingId === selected.event_id ? <EventVideo eventId={selected.event_id} /> : <EvidencePhoto key={eventImageUrl(selected)} event={selected} play={() => { setFocusId(selected.event_id); setPlayingId(selected.event_id); }} />}</div>
        <div className="desk-evidence-tools"><div className="desk-tabs" role="group" aria-label="תצוגת האירוע"><button aria-pressed={playingId !== selected.event_id} onClick={() => setPlayingId(null)}>תמונה</button><button aria-pressed={playingId === selected.event_id} onClick={() => { setFocusId(selected.event_id); setPlayingId(selected.event_id); }}>קליפ</button></div>
          <button className="button primary" onClick={() => navigate(`events?event=${encodeURIComponent(selected.event_id)}`)}>{canPeople ? 'בדיקת האירוע' : 'פרטי האירוע'} <ArrowLeft /></button></div>
        <div className="desk-evidence-facts"><div><h3>{evidenceName}</h3><small>{selection && !selection.person ? "התאמה דומה · זהות לא מאומתת" : decision[selected.status]?.[0] || "החלטה לא זמינה"} · {dateTime(eventTime(selected))}</small></div>
          {canPeople && <div className="desk-related"><button className="button secondary" onClick={() => { request.current?.abort(); setResolving(false); setCandidates(null); setSelectionError(null); setTimelineSource(selected.sample_id ? { sample_id: selected.sample_id } : { event_id: selected.event_id }); }}><Search />מצא דומה בציר זמן</button>
          <button className="button secondary" disabled={resolving} onClick={() => { setFocusId(selected.event_id); inspectAppearances(selected); }}>פרטים ורצף הופעות</button></div>}
        </div>
        {resolving && <p role="status">מאתר פנים…</p>}{selectionError && <ErrorState error={selectionError} retry={() => inspectAppearances(selected)} />}
        {candidates && <section><h3>אילו פנים לחפש?</h3><div className="face-candidates">{candidates.map((sample, index) => <button key={sample.sample_id} onClick={() => { select({ name: "לא מזוהה", photo: sample.image, source: { sample_id: sample.sample_id } }); setDetails(true); }}><Photo src={sample.image} /><span>פנים {index + 1}</span></button>)}</div></section>}
      </> : <Empty icon={Camera} title={filtersActive || selection ? "לא נמצאו אירועים מתאימים" : "אין אירועים להצגה"} text="כאן תופיע תמונת האירוע מהמצלמה." action={hasPermission(session, 'intercom') && <button className="button secondary" onClick={() => navigate("live")}><Camera />מצלמות</button>} />}
      <dl className="desk-summary" aria-label="סיכום פעילות"><div><dt>אירועים היום</dt><dd>{summary?.events_24h ?? "—"}</dd></div><div><dt>זיהויים היום</dt><dd>{summary?.recognized_24h ?? "—"}</dd></div>{canReview && <div><dt><button onClick={() => navigate("review")}>תמונות לבדיקה</button></dt><dd>{health?.error ? "—" : health?.data?.queue ?? "—"}</dd></div>}</dl>
      {rows.length > 1 && <section className="desk-recent-mobile"><header><h3>אירועים נוספים</h3><button className="text-button" onClick={() => { setQueueTab("events"); setMobilePane("queue"); }}>כל האירועים <ArrowLeft /></button></header>
        {[...rows].reverse().filter(event => event.event_id !== selected?.event_id).slice(0,3).map(event => <EventRow key={event.event_id} event={event} people={people} selected={false} onSelect={focusEvent} />)}
      </section>}
    </section>
    <button className="desk-return-evidence button secondary" onClick={() => setMobilePane("evidence")}>חזרה לתמונת האירוע <ArrowLeft /></button>
    {canPeople && timelineSource && <Modal title="פנים דומות בציר זמן" onClose={() => setTimelineSource(null)} wide><FaceExplorer source={timelineSource} session={session} initialView="timeline" compact /></Modal>}
    {canPeople && editor && <PersonEditor person={{ name: "", files: [] }} onClose={() => setEditor(false)} onSaved={() => { setEditor(false); dashboard.reload(); }} />}
    {canReview && picker && <UnknownPicker onClose={() => setPicker(false)} onSelect={value => { select(value); setPicker(false); setDetails(true); }} />}
    {canPeople && details && selection && <Modal title={selection.name} onClose={() => setDetails(false)} wide>
      {loading ? <Loading /> : error ? <ErrorState error={error} retry={() => setRetry(v => v + 1)} /> : <>{rows.length ? <ClipSequence key={`${currentSource}-${page}`} events={rows} people={people} selection={selection} total={appearances.data?.total || 0} onFindSimilar={event => { setDetails(false); setTimelineSource(event.sample_id ? { sample_id: event.sample_id } : { event_id: event.event_id }); }} /> : <Empty icon={Camera} title="אין אירועים להצגה" />}{(appearances.data?.total || 0) > 60 && <HistoryPages page={page} count={rows.length} total={appearances.data.total} onChange={setPage} />}</>}
      <div className="home-detail-actions"><button className="button secondary" onClick={() => setDetails(false)}>חזרה לאירועים</button><button className="text-button" onClick={() => { location.hash = `/faces?${query(selection.source)}`; }}>חיפוש מורחב <ArrowLeft /></button></div>
    </Modal>}
  </div>;
}

function UnknownPicker({ onClose, onSelect }) {
  const unknowns = useResource("unknowns");
  return <Modal title="לא מזוהים" onClose={onClose} wide>
    {unknowns.loading ? <Loading /> : unknowns.error ? <ErrorState error={unknowns.error} retry={unknowns.reload} /> : unknowns.data?.length ? <div className="home-unknown-grid">{unknowns.data.filter(group => group.length).map((group, i) => { const face = group[0]; return <button key={face.id} onClick={() => onSelect({ name: `לא מזוהה ${i + 1}`, photo: `media/unknowns/${face.id}.jpg`, source: { unknown_id: face.id } })}><Photo src={`media/unknowns/${face.id}.jpg`} /><b>לא מזוהה {i + 1}</b><span>{group.length} תמונות דומות</span><small>{face.camera || "—"} · {dateTime(face.event_ts || face.ts)}</small></button>; })}</div> : <Empty icon={Search} title="אין פנים לא מזוהות" />}
  </Modal>;
}

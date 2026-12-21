import React, { Component, useEffect, useMemo, useRef, useState } from "react";
import { version as VERSION } from "../package.json";
import {
  Activity, AlertTriangle, BookOpenCheck, Bot, Camera, ChevronDown, ChevronLeft,
  ClipboardCheck, DoorOpen, Gauge, Home, Images, MessageCircle, Moon, Search, Settings,
  ShieldCheck, Sparkles, Sun, UserPlus, Users, WandSparkles, Wrench, X,
} from "lucide-react";
import { useResource } from "./hooks.js";
import { hasPermission } from "./permissions.js";
import { AlertCenter } from "./AlertCenter.jsx";
import { ToastProvider } from "./ui.jsx";
import { EventsPage, PeoplePage, ReviewPage } from "./pages/Daily.jsx";
import { DashboardPage } from "./pages/Home.jsx";
import { FacesPage } from "./pages/Faces.jsx";
import { Access1Page } from "./pages/Access1.jsx";
import { CamerasPage, GuestsPage, LivenessPage } from "./pages/Security.jsx";
import { AutomationsPage, HealthPage } from "./pages/Management.jsx";
import { AdvancedPage, CalibrationPage, LearningPage, SettingsPage } from "./pages/Advanced.jsx";
import { BotsPage } from "./pages/Bots.jsx";
import { SetupPage } from "./pages/Setup.jsx";
import { ResourcesPage } from "./pages/Resources.jsx";

const pages = {
  home: { title: "מבט כללי", subtitle: "אירועים ומיקומים אחרונים", icon: Home, component: DashboardPage },
  review: { title: "דורש טיפול", subtitle: "אישור מהיר של אירועים לא ודאיים", icon: ClipboardCheck, component: ReviewPage },
  events: { title: "אירועים ותחקור", subtitle: "חיפוש, קליפים ומסלולים", icon: Activity, component: EventsPage },
  people: { title: "אנשים", subtitle: "תמונות והופעות של האנשים שלך", icon: Users, component: PeoplePage },
  faces: { title: "גלריה וחיפוש", subtitle: "חפש פנים וצפה בהופעות מכל המצלמות", icon: Images, component: FacesPage },
  access1: { title: "בקרת כניסה", subtitle: "חיבור ותוצאות Access1", icon: DoorOpen, component: Access1Page },
  live: { title: "מצלמות", subtitle: "תמונה חיה ואיכות זיהוי", icon: Camera, component: CamerasPage },
  liveness: { title: "הגנה מזיוף", subtitle: "בדיקת אדם חי מול תמונה או מסך", icon: ShieldCheck, component: LivenessPage },
  guests: { title: "אורחים", subtitle: "גישה זמנית ומבוקרת", icon: UserPlus, component: GuestsPage },
  bots: { title: "רישום דרך הודעות", subtitle: "חיבור ערוצי הודעות לרישום אנשים", icon: MessageCircle, component: BotsPage },
  automations: { title: "אוטומציות", subtitle: "חיבור שימושי ל־Home Assistant", icon: Bot, component: AutomationsPage },
  management: { title: "הגדרות מערכת", subtitle: "חיבורים, כללי זיהוי ואבחון", icon: Settings, component: ManagementMenu },
  health: { title: "תקינות המערכת", subtitle: "Frigate, MQTT, ביצועים ואחסון", icon: Gauge, component: HealthPage },
  learning: { title: "למידה מבוקרת", subtitle: "כלי שיפור שאינם משנים זהות לבד", icon: BookOpenCheck, component: LearningPage },
  calibration: { title: "כיול דיוק", subtitle: "המלצות המבוססות על אימותים שלך", icon: Sparkles, component: CalibrationPage },
  setup: { title: "הגדרה ראשונית", subtitle: "חיבור, מצלמות ובדיקת הליכה", icon: WandSparkles, component: SetupPage },
  resources: { title: "משאבים ואבחון", subtitle: "ביצועי עיבוד וזרם לפי מצלמה", icon: Gauge, component: ResourcesPage },
  settings: { title: "הגדרות", subtitle: "ברירות מחדל, פרטיות וגיבוי", icon: Settings, component: SettingsPage },
  advanced: { title: "כלים מתקדמים", subtitle: "גוף, סנכרון, מפה, לוגים וכלי מנוע", icon: Wrench, component: AdvancedPage },
};

const destinations = [
  { id: "home", title: "בית", icon: Home, pages: ["home"] },
  { id: "events", title: "פעילות", icon: Activity, pages: ["events", "review", "faces"] },
  { id: "people", title: "אנשים", icon: Users, pages: ["people"] },
  { id: "live", title: "מצלמות", icon: Camera, pages: ["live"] },
];
const activityViews = [["events", "אירועים"], ["review", "לבדיקה"], ["faces", "חיפוש פנים"]];
const settingsGroups = [
  ["מערכת וחיבורים", ["settings", "setup", "automations", "bots"]],
  ["כניסה והרשאות", ["access1", "guests", "liveness"]],
  ["אבחון ושירות", ["health", "resources"]],
];

const pageTabs = { home: 'dashboard', events: 'activity', review: 'unknowns', people: 'users', faces: 'users',
  live: 'intercom', liveness: 'liveness', guests: 'guests', automations: 'automations', health: 'health-center', calibration: 'calibration' };
function permittedPage(id, session) {
  if (!session) return false;
  // Standalone: no messaging bots (offline) and no Home Assistant roles (inside the bots page).
  if (id === 'bots' && session.data?.edition === 'standalone') return false;
  if (id === 'management') return ['guests', 'liveness', 'automations', 'health', 'calibration'].some(key => hasPermission(session, pageTabs[key]));
  return hasPermission(session, pageTabs[id] || '*');
}

function SettingsLinks({ group, ids, navigate }) {
  return <nav aria-label={group} className="workspace-directory-items">{ids.map(id => {
    const { title, subtitle, icon: Icon } = pages[id];
    return <button key={id} onClick={() => navigate(id)}>
      <span className={`settings-topic-icon topic-${id}`}><Icon aria-hidden="true" /></span><span><strong>{title}</strong><small>{subtitle}</small></span><ChevronLeft aria-hidden="true" />
    </button>;
  })}</nav>;
}

function ManagementMenu({ navigate, session }) {
  const [filter, setFilter] = useState("");
  const matches = id => permittedPage(id, session) && `${pages[id].title} ${pages[id].subtitle}`.includes(filter.trim());
  const groups = settingsGroups.map(([group, ids]) => [group, ids.filter(matches)]).filter(([, ids]) => ids.length);
  const advanced = ["calibration", "learning", "advanced"].filter(matches);
  return <section className="workspace-directory">
    <header className="settings-heading"><h1>הגדרות מערכת</h1><label><Search /><input type="search" aria-label="חיפוש בהגדרות" placeholder="חיפוש בהגדרות" value={filter} onChange={event => setFilter(event.target.value)} /></label></header>
    <div className="settings-groups">{groups.map(([group, ids]) => <section key={group}>
      <h2>{group}</h2><SettingsLinks group={group} ids={ids} navigate={navigate} />
    </section>)}</div>
    {!!advanced.length && <details key={Boolean(filter.trim())} open={filter.trim() ? true : undefined} className="advanced-settings"><summary>כלי שירות מתקדמים</summary>
      <SettingsLinks group="כלי שירות מתקדמים" ids={advanced} navigate={navigate} />
    </details>}
    {!groups.length && !advanced.length && <p role="status">לא נמצאו הגדרות מתאימות</p>}
  </section>;
}

function WalkTestNotice({ session, navigate }) {
  const identity = session.data?.role === "admin" && !session.error ? session.data.id || "local" : null;
  const [denied, setDenied] = useState(null);
  const walk = useResource("setup/walk-test", { poll: 5000, enabled: Boolean(identity && identity !== denied) });
  useEffect(() => { if (walk.error?.status === 403) setDenied(identity); }, [identity, walk.error]);
  if (!identity || denied === identity || walk.error || !walk.data?.active || !walk.data.camera) return null;
  return <aside className="walk-test-notice" role="status">
    <span>בדיקת זיהוי פעילה ב־<bdi>{walk.data.camera}</bdi>. בקשות כניסה ממצלמה זו מושהות.</span>
    <button className="text-button" onClick={() => navigate(`setup?camera=${encodeURIComponent(walk.data.camera)}`)}>חזרה לבדיקה <ChevronLeft /></button>
  </aside>;
}

function readRoute() {
  return location.hash.replace(/^#?\/?/, "") || "home";
}
function resolvePage(route) {
  const key = route.split(/[/?]/)[0];
  if (key === "intercom") return new URLSearchParams(route.split("?")[1]).get("camera") ? "setup" : "live";
  return Object.hasOwn(pages, key) ? key : "home";
}
function savedTheme() {
  try { return localStorage.getItem("faceid-theme") === "light" ? "light" : "dark"; }
  catch { return "dark"; }
}

const headerTime = new Intl.DateTimeFormat("he-IL", { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
const headerDate = new Intl.DateTimeFormat("he-IL", { day: "numeric", month: "short", year: "numeric" });

function OperatorClock() {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const timer = setInterval(() => setNow(new Date()), 1000);
    return () => clearInterval(timer);
  }, []);
  return <time className="operator-clock" dateTime={now.toISOString()} title="זמן מקומי במכשיר"><strong>{headerTime.format(now)}</strong><small dir="rtl">{headerDate.format(now)}</small></time>;
}

function Shell() {
  const [route, setRoute] = useState(readRoute);
  const page = resolvePage(route);
  const [theme, setTheme] = useState(savedTheme);
  const [searchOpen, setSearchOpen] = useState(false);
  const [search, setSearch] = useState("");
  const searchInput = useRef(null);
  const workspaceMenu = useRef(null);
  useEffect(() => {
    const closeMenu = event => {
      if (workspaceMenu.current?.open && !workspaceMenu.current.contains(event.target)) workspaceMenu.current.open = false;
    };
    window.addEventListener("pointerdown", closeMenu);
    return () => window.removeEventListener("pointerdown", closeMenu);
  }, []);
  const health = useResource("health", { poll: 15000 });
  const session = useResource("session", { poll: 15000 });
  useEffect(() => {
    const onHash = () => setRoute(readRoute());
    const onKey = event => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
        event.preventDefault(); setSearchOpen(value => !value);
      }
      if (event.key === "Escape") setSearchOpen(false);
    };
    window.addEventListener("hashchange", onHash);
    window.addEventListener("keydown", onKey);
    return () => { window.removeEventListener("hashchange", onHash); window.removeEventListener("keydown", onKey); };
  }, []);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try { localStorage.setItem("faceid-theme", theme); } catch { /* The theme still applies when storage is blocked. */ }
  }, [theme]);
  useEffect(() => {
    if (!searchOpen) return undefined;
    const previous = document.activeElement;
    searchInput.current?.focus();
    return () => previous?.focus?.();
  }, [searchOpen]);
  // A blank installation opens the setup wizard once; an upgrade keeps its dashboard.
  const setupOpened = useRef(false);
  useEffect(() => {
    if (setupOpened.current || health.data?.setup?.state !== "fresh" || !permittedPage('setup', session)) return;
    setupOpened.current = true;
    if (page === "home") navigate("setup");
  }, [health.data, page, session.data]);
  function navigate(target) {
    if (workspaceMenu.current) workspaceMenu.current.open = false;
    location.hash = `/${target}`;
    setRoute(target); setSearchOpen(false); setSearch("");
  }
  const destination = destinations.find(item => item.pages.includes(page));
  const WorkspaceIcon = destination?.icon || Settings;
  const CurrentPage = pages[page].component;
  const reviewCount = health.error ? null : health.data?.queue;
  const searchResults = useMemo(() => {
    const q = search.trim().toLowerCase();
    const rank = item => item.title === q ? 0 : item.title.startsWith(q) ? 1 : item.title.includes(q) ? 2 : 3;
    return Object.entries(pages)
      .filter(([id, item]) => permittedPage(id, session) && (!q || `${item.title} ${item.subtitle}`.toLowerCase().includes(q)))
      .sort(([, first], [, second]) => q ? rank(first) - rank(second) : 0);
  }, [search, session.data, session.loading, session.error]);
  return <div className="workspace-app app-shell" dir="rtl" data-workspace={page}>
    <a className="skip-content" href="#workspace-content" onClick={event => { event.preventDefault(); document.getElementById("workspace-content")?.focus(); }}>דלג לתוכן</a>
    <header className="workspace-header">
      <button className="workspace-brand" onClick={() => navigate("home")} aria-label="FaceID — חזרה למבט כללי">
        <svg className="workspace-brand-symbol" viewBox="0 0 78 48" aria-hidden="true"><path d="M36 23C24 3 5 5 5 24s19 22 31 1l7-12C54-4 73 5 73 24s-19 22-30 5L36 18" fill="none" stroke="currentColor" strokeWidth="7" strokeLinecap="round" /></svg><span className="workspace-brand-name">HOME<span>ii</span><small>FaceID</small></span>
      </button>
      <OperatorClock />
      <div className="workspace-tools">
        <button className="workspace-search-toggle" onClick={() => setSearchOpen(true)} aria-label="חיפוש מסך או פעולה"><Search /><span>חיפוש</span><kbd>⌘ K</kbd></button>
        <button className="icon-button" onClick={() => setTheme(theme === "dark" ? "light" : "dark")} aria-label={theme === "dark" ? "מעבר למצב בהיר" : "מעבר למצב כהה"}>{theme === "dark" ? <Sun /> : <Moon />}</button>
      </div>
      <div className="operator-context">
        <details className="destination-picker" ref={workspaceMenu} onKeyDown={event => {
          if (event.key === "Escape" && workspaceMenu.current.open) { event.stopPropagation(); workspaceMenu.current.open = false; workspaceMenu.current.querySelector("summary").focus(); }
        }}>
          <summary aria-label="בחירת מרחב עבודה"><span className="operator-disc"><WorkspaceIcon /></span><strong>{destination?.title || "הגדרות"}</strong><ChevronDown /></summary>
      <nav className="workspace-primary-nav" aria-label="אזורים ראשיים">
        {destinations.filter(item => permittedPage(item.id, session)).map(item => { const Icon = item.icon; return <button key={item.id} className={destination?.id === item.id ? "active" : ""} aria-current={destination?.id === item.id ? "page" : undefined} onClick={() => navigate(item.id)}><Icon /><span>{item.title}</span></button>; })}
      </nav>
        </details>
        {hasPermission(session, 'users') && <AlertCenter session={session} />}
        {permittedPage('management', session) && <button className="icon-button workspace-settings" onClick={() => navigate("management")} title="הגדרות מערכת" aria-label="הגדרות מערכת" aria-current={!destination ? "page" : undefined}><Settings /></button>}
      </div>
    </header>
    {page !== "setup" && <WalkTestNotice session={session} navigate={navigate} />}
    <main className="workspace-content" id="workspace-content" tabIndex={-1}>
      {destination?.id === "events" && <nav className="workspace-subnav" aria-label="תצוגות פעילות">
        {activityViews.filter(([id]) => permittedPage(id, session)).map(([id, label]) => <button key={id} className={page === id ? "active" : ""} aria-current={page === id ? "page" : undefined} onClick={() => navigate(id)}>
          {label}{id === "review" && reviewCount > 0 && <span className="workspace-count">{reviewCount > 99 ? "99+" : reviewCount}</span>}
        </button>)}
      </nav>}
      {!destination && page !== "management" && page !== "setup" && permittedPage('management', session) && <button className="settings-back text-button" onClick={() => navigate("management")}>הגדרות מערכת <ChevronLeft /></button>}
      {session.loading ? <p role="status">טוען הרשאות משתמש…</p> : session.error ? <div className="page-crash" role="alert"><p>לא ניתן לקרוא את הרשאות המשתמש.</p><button className="button secondary" onClick={session.reload}>נסה שוב</button></div>
        : !permittedPage(page, session) ? <section className="page-crash" role="status"><ShieldCheck /><div><h1>אין הרשאה למסך הזה</h1><p>מנהל המערכת יכול להגדיר גישה עבור חשבון Home Assistant שלך.</p></div></section>
          : <PageBoundary key={route} page={page}><CurrentPage navigate={navigate} health={health} session={session} /></PageBoundary>}
    </main>
    <div id="workspace-dialogs" />
    <footer className="workspace-footer"><span>FaceID {session.data?.edition === "standalone" ? `${session.data.build || VERSION} · Standalone` : VERSION}</span><span>{session.data?.role === "admin" ? "מנהל מערכת" : session.data?.role || "משתמש"} · {session.data?.name || "Home Assistant"}</span></footer>
    {searchOpen && <div className="workspace-search-backdrop" onMouseDown={() => setSearchOpen(false)}>
      <section className="workspace-search-dialog" role="dialog" aria-modal="true" aria-label="חיפוש מסך או פעולה" onMouseDown={event => event.stopPropagation()} onKeyDown={event => {
        if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); setSearchOpen(false); return; }
        if (event.key !== "Tab") return;
        const controls = event.currentTarget.querySelectorAll('button:not([disabled]),input,[href],[tabindex="0"]');
        const first = controls[0], last = controls[controls.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
      }}>
        <div className="workspace-search-input"><Search /><input ref={searchInput} aria-label="חיפוש מסך או פעולה" placeholder="לאן לעבור?" value={search} onChange={event => setSearch(event.target.value)} onKeyDown={event => { if (event.key === "Enter" && searchResults[0]) { event.preventDefault(); navigate(searchResults[0][0]); } }} /><button className="icon-button" aria-label="סגירת חיפוש" onClick={() => setSearchOpen(false)}><X /></button></div>
        <div className="workspace-search-results">{searchResults.map(([id, item]) => { const Icon = item.icon; return <button onClick={() => navigate(id)} key={id}><Icon /><span><b>{item.title}</b><small>{item.subtitle}</small></span><ChevronLeft /></button>; })}{!searchResults.length && <p role="status">לא נמצאו מסכים מתאימים</p>}</div>
        <div className="workspace-search-help">Enter לפתיחת התוצאה הראשונה · Esc לסגירה</div>
      </section>
    </div>}
  </div>;
}

class PageBoundary extends Component {
  constructor(props) { super(props); this.state = { error: null }; }
  static getDerivedStateFromError(error) { return { error }; }
  componentDidUpdate(previous) { if (previous.page !== this.props.page && this.state.error) this.setState({ error: null }); }
  render() {
    if (!this.state.error) return this.props.children;
    return <div className="page-crash"><AlertTriangle /><div><span className="eyebrow">המסך לא נטען</span><h1>נתקלנו בתקלה מקומית</h1><p>שאר המערכת ממשיכה לפעול. אפשר לעבור למסך אחר או לנסות לטעון מחדש.</p><details><summary>פרטים טכניים</summary><code>{this.state.error.message}</code></details><button className="button primary" onClick={() => location.reload()}>טעינה מחדש</button></div></div>;
  }
}

export default function App() { return <ToastProvider><Shell /></ToastProvider>; }

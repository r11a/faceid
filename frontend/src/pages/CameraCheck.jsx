import React, { useEffect, useState } from 'react';
import { ArrowRight, CheckCircle2, CircleAlert, Play, Square } from 'lucide-react';
import { LiveFrame } from './Security.jsx';
import { Panel } from '../ui.jsx';
import { assetUrl } from '../api.js';
import { WalkResults } from './setupChecks.jsx';

const stages = ['שימוש', 'תמונה', 'בדיקת זיהוי'];

/** One camera, one check. Service controls reuse the existing setup components. */
export function CameraCheck({ camera, profile = {}, direct = false, setup, walkTest, onSaved, onClose, advanced, wake, readiness }) {
  const [step, setStep] = useState(walkTest.data?.active && walkTest.data?.camera === camera ? 2 : 0);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [purpose, setPurpose] = useState(profile.role || 'observation');
  const [facts, setFacts] = useState(null);
  const [applyRecommended, setApplyRecommended] = useState(false);
  const [frameReady, setFrameReady] = useState(false);
  const [advancedUsed, setAdvancedUsed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [started, setStarted] = useState(false);
  const [sessionStart, setSessionStart] = useState(null);
  const data = walkTest.data || {};
  const activeHere = data.active && data.camera === camera;
  const sameTest = sessionStart !== null && data.camera === camera && data.started_at === sessionStart;
  const running = activeHere && sameTest;
  const otherTest = data.active && !running;
  const results = sameTest && !walkTest.error ? data.results || [] : [];
  const recognized = results.filter(result => result.person && (!result.outcome || result.outcome === "recognized"));
  const run = async work => {
    setBusy(true); setError('');
    try { await work(); } catch (failure) { setError(failure.message || 'הפעולה לא הושלמה. אפשר לנסות שוב.'); }
    finally { setBusy(false); }
  };
  useEffect(() => {
    // Initial resource loading may finish after this journey has mounted.
    // Bind resumed results to their session, including after it expires.
    if (activeHere && sessionStart === null && Number.isFinite(data.started_at)) {
      setSessionStart(data.started_at); setStarted(true); setStep(2);
    }
  }, [activeHere, data.started_at, sessionStart]);
  useEffect(() => {
    if (step !== 1) return undefined;
    let current = true;
    setFacts(null);
    setup(`cameras/${encodeURIComponent(camera)}/probe`, {}).then(value => {
      if (current) setFacts(value);
    }).catch(() => { if (current) setFacts({ ok: false }); });
    return () => { current = false; };
  }, [camera, direct, step, setup]);
  const save = () => run(async () => {
    if (!frameReady || showAdvanced) return;
    if (purpose !== (profile.role || 'observation')) {
      await setup(`cameras/${encodeURIComponent(camera)}/role`, { role: purpose });
    }
    if (applyRecommended && !advancedUsed && facts?.ok && facts.recommendation) {
      const { gpu_decode, decode_width, decode_step } = facts.recommendation;
      await setup('apply', { cameras: { [camera]: { gpu_decode, decode_width, decode_step } } });
    }
    if (!direct && profile.event_source !== "native") await setup(`cameras/${encodeURIComponent(camera)}/validate`, {});
    onSaved?.(); setStep(2);
  });
  const start = () => run(async () => {
    const session = await setup('walk-test', { camera, seconds: 120 });
    if (!Number.isFinite(session?.started_at)) throw new Error('לא ניתן לאמת את תחילת הבדיקה. רענן את מצב הבדיקה לפני ניסיון נוסף.');
    setSessionStart(session.started_at);
    setStarted(true); walkTest.reload();
  });
  const stopSession = () => setup('walk-test/stop', { camera, started_at: sessionStart });
  const stop = () => run(async () => { await stopSession(); walkTest.reload(); });
  const close = () => run(async () => {
    if (running) { await stopSession(); walkTest.reload(); }
    onClose();
  });
  return <section className="camera-check" data-step={step}>
    <div className="camera-check-heading"><button className="button ghost" onClick={close} disabled={busy}><ArrowRight />חזרה למצלמות</button>
      <span className="camera-check-divider" aria-hidden="true">/</span><h1>{camera}</h1><span className="muted">הגדרה ובדיקה</span></div>
    <div className="camera-check-layout"><aside className="camera-check-sidebar"><h2>הגדרת מצלמה</h2>
    <ol className="camera-check-steps" aria-label="שלבי בדיקת המצלמה">{stages.map((label, index) =>
      <li key={label} aria-current={index === step ? 'step' : undefined} className={index <= step ? 'reached' : ''}>
        <span>{index < step ? <CheckCircle2 /> : index + 1}</span><div>{label}<small>{['מטרת המצלמה', 'אישור אזור הזיהוי', 'מעבר רגיל מול המצלמה'][index]}</small></div></li>)}</ol>
      <p className="camera-check-sidebar-note">המצלמה וההגדרות שלה נשארות במקום אחד. אפשר לחזור לכאן בכל עת.</p>
    </aside><div className="camera-check-body">
    {error && <div className="error" role="alert">{error}</div>}
    {readiness}
    {step === 0 && wake}
    {step === 0 && <Panel><h2>מה התפקיד של המצלמה?</h2><p className="muted">ההגדרות הקיימות נשמרות. הרשאות כניסה מנוהלות בכרטיסי האנשים.</p>
      <label>שימוש במצלמה<select aria-label="שימוש במצלמה" value={purpose} onChange={event => setPurpose(event.target.value)}>
        <option value="observation">זיהוי אנשים</option><option value="entry">כניסה</option><option value="exit">יציאה</option>
        <option value="entry_exit">כניסה ויציאה</option><option value="intercom">אינטרקום</option><option value="restricted">אזור מוגבל</option>
      </select></label><div className="button-row"><button className="button primary" onClick={() => setStep(1)}>המשך לתמונה</button></div>
    </Panel>}
    {step === 1 && <Panel><h2>זו התמונה של אזור הזיהוי?</h2><p className="muted">ודא שאפשר לראות בבירור את המקום שבו אנשים עוברים. התאמת העיבוד נבדקת ברקע.</p>
      {!showAdvanced && <LiveFrame camera={camera} autoRefresh onFrameState={setFrameReady} />}
      <div className="camera-check-note" role="status">{advancedUsed ? 'ההגדרות שבחרת בפרטים המתקדמים יישמרו. אשר את התמונה לאחר סגירת הפרטים.'
        : facts === null ? 'בודק את חיבור המצלמה…' : facts.ok ? 'החיבור נבדק. הגדרות העיבוד הקיימות יישמרו אלא אם תבחר לשמור את ההמלצה.'
          : 'לא הצלחנו לבדוק את הזרם. ההגדרות הקיימות יישמרו; אפשר לבדוק את החיבור בפרטים המתקדמים.'}</div>
      {facts?.ok && facts.recommendation && !advancedUsed && <label className="face-check"><input type="checkbox" aria-label="שמירת המלצת עיבוד" checked={applyRecommended} onChange={event => setApplyRecommended(event.target.checked)} />שמירת המלצת עיבוד: {facts.recommendation.gpu_decode ? "GPU" : "מעבד"}, רוחב {facts.recommendation.decode_width || "מקורי"}, כל פריים {facts.recommendation.decode_step}</label>}
      {facts?.box_matching === false && <p className="camera-check-note"><CircleAlert />מקורות התמונה מציגים יחס תמונה שונה. כדאי לתקן זאת בפרטי החיבור לפני בדיקת הזיהוי.</p>}
      {!frameReady && <p className="muted">ממתינים לתמונה זמינה לפני אישור המצלמה.</p>}
      <div className="button-row"><button className="button primary" disabled={busy || showAdvanced || !frameReady || (facts === null)} onClick={save}>התמונה נכונה — שמירה והמשך</button>
        <button className="button secondary" disabled={busy} onClick={() => setStep(0)}>חזרה</button></div>
    </Panel>}
    {step === 2 && <Panel><h2>{recognized.length ? 'הבדיקה הצליחה' : 'עבור מול המצלמה כרגיל'}</h2>
      <p className="muted">{recognized.length ? 'הזיהוי התקבל מהמצלמה בבדיקה הזאת. אפשר לחזור לשימוש רגיל.' : 'הבדיקה תציג את האדם שזוהה ואת זמן התגובה. אדם שטרם נרשם יש להוסיף במסך אנשים.'}</p>
      {!showAdvanced && <LiveFrame camera={camera} autoRefresh />}
      <div className="camera-check-note" role="status">{running ? `בדיקה פעילה · נותרו ${data.remaining_seconds ?? '—'} שניות · בקשות ל־Access1 ממצלמה זו מושהות`
        : otherTest ? `בדיקה כבר פועלת במצלמה ${data.camera}. סיים אותה לפני התחלת בדיקה נוספת.`
          : started && sameTest && !recognized.length ? 'לא התקבל זיהוי בבדיקה. ודא שהאדם רשום ושהפנים נראות בבירור, ונסה שוב.'
            : 'עם התחלת הבדיקה, בקשות ל־Access1 ממצלמה זו יושהו למשך הבדיקה.'}</div>
      {walkTest.error && <p className="error" role="alert">לא ניתן לקרוא את תוצאות הבדיקה. נסה לרענן; אין כאן אישור להצלחת הזיהוי.</p>}
      <WalkResults results={results} />
      <a className="button secondary" href={assetUrl("acquisition-diagnostics")} target="_blank" rel="noopener noreferrer">דף הקלטת זיהוי ואבחון</a>
      <div className="button-row">{running ? <button className="button secondary" disabled={busy} onClick={stop}><Square />עצירת בדיקה</button>
        : <button className="button primary" disabled={busy || otherTest || walkTest.loading || Boolean(walkTest.error)} onClick={start}><Play />התחל בדיקת זיהוי</button>}
        {recognized.length > 0 && <button className="button primary" disabled={busy} onClick={close}>סיום וחזרה למצלמות</button>}
        {!running && <button className="button secondary" disabled={busy} onClick={() => setStep(1)}>בדיקת התמונה</button>}</div>
    </Panel>}
    {advanced && <details className="camera-check-service" onToggle={event => { const open = event.currentTarget.open; setShowAdvanced(open); setFrameReady(false); if (open) setAdvancedUsed(true); }}><summary>פרטים מתקדמים וחיבור</summary>{showAdvanced && advanced}</details>}
    </div></div>
  </section>;
}

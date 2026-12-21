import React, { useEffect, useState } from "react";
import { ExternalLink, Play, RefreshCw, Square } from "lucide-react";
import { api } from "../api.js";
import { useResource } from "../hooks.js";
import { Badge, Panel } from "../ui.jsx";

function OpenFrigate({ tr }) {
  const embedded = /^\/faceid(?:\/|$)/.test(window.location.pathname);
  const [route, setRoute] = useState("checking");
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!embedded) return;
    let active = true;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 4000);
    setRoute("checking");
    (async () => {
      try {
        const response = await fetch("/frigate/", { mode: "same-origin", credentials: "same-origin", cache: "no-store", signal: controller.signal });
        let result = "error";
        if (response.status === 404) result = "missing";
        else if (response.status === 401 || response.status === 403) result = "restricted";
        else if (response.ok && (response.headers.get("content-type") || "").includes("text/html")) {
          const html = await response.text();
          const frigate = /<title>\s*Frigate\s*<\/title>/i.test(html) && /["']\/frigate\/assets\//.test(html);
          result = frigate ? "proxy" : response.redirected ? "restricted" : "missing";
        }
        if (active) setRoute(result);
      } catch {
        if (active) setRoute("error");
      } finally {
        clearTimeout(timer);
      }
    })();
    return () => { active = false; clearTimeout(timer); controller.abort(); };
  }, [embedded, attempt]);

  if (embedded && route === "checking") return <small role="status">{tr("בודק קישור ל־Frigate…", "Checking Frigate link…")}</small>;
  if (embedded && route === "error") return <>
    <small role="status">{tr("הקישור ל־Frigate דרך Access1 אינו זמין כרגע.", "The Access1 link to Frigate is unavailable.")}</small>
    <button className="button secondary" onClick={() => setAttempt(n => n + 1)}><RefreshCw />{tr("ניסיון נוסף", "Retry")}</button>
  </>;
  if (embedded && route === "restricted") return <a className="button secondary" target="_blank" rel="noopener noreferrer" href="/frigate/"><ExternalLink />{tr("בדיקת גישה דרך Access1", "Check access through Access1")}</a>;
  const direct = !embedded || route === "missing";
  return <>
    {embedded && direct && <small>{tr("בגרסת Access1 זו אין קישור מובנה ל־Frigate.", "This Access1 server has no Frigate proxy.")}</small>}
    <a className="button secondary" target="_blank" rel="noopener noreferrer" href={direct ? `https://${window.location.hostname}:8971/` : "/frigate/"}>
      <ExternalLink />{direct && embedded ? tr("פתיחת Frigate ישירות", "Open Frigate directly") : tr("פתיחת Frigate · הקלטות ואחסון", "Open Frigate · Recordings and storage")}
    </a>
    <small>{tr("הכניסה באמצעות חשבון Frigate.", "Sign in with your Frigate account.")}</small>
  </>;
}

export function RecorderPanel() {
  const tr = (he, en) => globalThis.document?.documentElement?.lang?.startsWith("en") ? en : he;
  const status = useResource("recorder");
  const pollStatus = !status.error && !status.data?.last_error;
  useEffect(() => {
    if (!pollStatus) return;
    const timer = setInterval(status.reload, 6000);
    return () => clearInterval(timer);
  }, [pollStatus, status.reload]);
  const [pending, setPending] = useState("");
  const [sending, setSending] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [playbackVerified, setPlaybackVerified] = useState(false);
  const [capacity, setCapacity] = useState("");
  const data = status.data;
  const storage = data?.storage;
  const locked = sending || data?.busy || Boolean(status.error);
  const stopNeeded = data?.running || data?.desired_running;
  const minCapacity = (data?.cap_gb || 0) + 1;
  const validCapacity = /^\d+$/.test(capacity) && Number(capacity) >= minCapacity && Number(capacity) <= 100000;
  const gib = bytes => Number.isFinite(bytes) ? (bytes / 2 ** 30).toLocaleString(undefined, { maximumFractionDigits: 1 }) : "—";
  const reasons = {
    root_low: tr("אין די מקום פנוי בדיסק המערכת. פנו מקום לפני הפעלת Frigate.", "System disk space is low. Free space before starting Frigate."),
    media_low: tr("אין די מקום פנוי להקלטות. בדקו את דיסק המדיה.", "Recording space is low. Check the media disk."),
    mount_missing: tr("דיסק ההקלטות אינו מחובר. חברו אותו לפני הפעלת Frigate.", "The recording disk is missing. Mount it before starting Frigate."),
    storage_unavailable: tr("לא ניתן לבדוק את אחסון ההקלטות.", "Recording storage could not be checked."),
    backup_unavailable: tr("עותק המקור אינו זמין להסרה. בדקו שנפח ההקלטות מחובר.", "The original copy cannot be removed. Check that the recording volume is mounted."),
    backup_changed: tr("עותק המקור השתנה. שמרו אותו ובדקו את האחסון בשרת.", "The original copy has changed. Keep it and check storage on the server."),
    backup_cleanup_failed: tr("הסרת עותק המקור לא הושלמה. בדקו את מצב האחסון לפני ניסיון נוסף.", "Original-copy removal did not finish. Check the storage before retrying."),
    recorder_image_missing: tr("חסרה גרסת תוכנה למקליט בהגדרות השרת. בדקו את התקנת החבילה.", "The recorder image is missing from the stack configuration. Check the installed package."),
    frigate_config_rejected: tr("Frigate לא אישר את הגדרות ההפעלה. בדקו את יומן שירות המקליט.", "Frigate configuration validation failed. Check the recorder service journal."),
    broker_start_failed: tr("שירות MQTT לא עלה. בדקו את יומן שירות המקליט.", "The MQTT broker failed to start. Check the recorder service journal."),
    frigate_not_ready: tr("Frigate לא השלים את ההפעלה בזמן. בדקו את יומן Frigate.", "Frigate did not become ready in time. Check the Frigate log."),
    frigate_login_failed: tr("אימות חשבון Frigate נכשל. בדקו את יומן שירות המקליט.", "Frigate account verification failed. Check the recorder service journal."),
    faceid_reload_failed: tr("הפעלת FaceID עם הגדרות המקליט נכשלה. בדקו את יומן שירות המקליט.", "FaceID could not load the recorder configuration. Check the recorder service journal."),
    recorder_start_failed: tr("הפעלת המקליט נכשלה. בדקו את יומן שירות המקליט.", "Recorder startup failed. Check the recorder service journal."),
    recorder_busy: tr("פעולת מקליט כבר מתבצעת. המתינו לסיומה.", "Another recorder action is in progress. Wait for it to finish."),
    cap_stop_first: tr("עצרו את Frigate לפני שינוי הקיבולת.", "Stop Frigate before changing capacity."),
    invalid_capacity: tr("הזינו מספר שלם בין 1 ל־100,000 GB.", "Enter a whole number from 1 to 100,000 GB."),
    cap_local_only: tr("באחסון רשת הגדירו מכסת אחסון ב־NAS.", "For network storage, set a quota on the NAS."),
    cap_no_space: tr("אין מספיק מקום להקצאה וליתרת המערכת. בחרו נפח קטן יותר או פנו מקום.", "There is insufficient space for this allocation and the system reserve. Choose a smaller limit or free space."),
    cap_too_small: tr("המדיה הקיימת גדולה מדי לנפח שבחרתם. הגדילו את המגבלה.", "Existing media will not fit in that capacity. Choose a larger limit."),
    cap_shrink: tr("ניתן להגדיל מגבלה קיימת.", "An existing limit can only be increased."),
    cap_unavailable: tr("לא ניתן להכין את דיסק ההקלטות. בדקו את האחסון המקומי בשרת.", "The recording volume could not be prepared. Check local storage on the server."),
    cap_copy_failed: tr("העתקת המדיה נכשלה. בדקו את הדיסק ואת יומן שירות המקליט לפני ניסיון נוסף.", "Media copy failed. Check the disk and recorder service log before retrying."),
  };
  reasons.recorder_must_be_stopped = reasons.cap_stop_first;
  const run = async action => {
    if (action === "remove_original" && (!playbackVerified || !data?.previous_media_backup)) return;
    if (locked || (action === "cap" && (stopNeeded || !validCapacity))) return;
    setPending(""); setFeedback(""); setSending(true);
    try {
      const body = action === "cap" ? { action, cap_gb: Number(capacity) } : action === "remove_original" ? { action, playback_verified: true } : { action };
      const updated = await api("recorder", { method: "POST", headers: { "X-FaceID-Setup": "1" }, body: JSON.stringify(body) });
      status.setData(updated);
    } catch (error) {
      setFeedback(reasons[error.message] || tr("לא התקבל אישור לפעולה. בדקו את המצב לפני ניסיון נוסף.", "Action unconfirmed. Check the recorder status before retrying.") + (error.status ? ` (HTTP ${error.status})` : ""));
    } finally {
      setSending(false); status.reload();
    }
  };
  const external = data?.mode === "external";
  return <Panel>
    <div className="panel-heading"><div><h2>{tr("מקליט ואחסון", "Recorder and storage")}</h2></div>
      {data && !status.error && <Badge tone={data.running ? "success" : "neutral"}>{data.running ? tr("Frigate פעיל", "Frigate running") : tr("Frigate כבוי", "Frigate stopped")}</Badge>}
    </div>
    {status.error ? <div className="button-row" role="status">
      <span>{tr("מצב המקליט אינו זמין.", "Recorder status unavailable.")}{status.error.status ? ` (HTTP ${status.error.status})` : ""}</span>
      <button className="button secondary" onClick={status.reload}><RefreshCw />{tr("רענון", "Refresh")}</button>
    </div> : !data ? <small role="status">{tr("קורא את מצב המקליט…", "Checking recorder…")}</small> : <>
      <div className="setting-row">
        <div><b>{tr("מקור ההקלטות", "Recording mode")}</b>
          <span>{external ? tr("ההקלטות מנוהלות במקליט החיצוני.", "Recordings are managed on the external NVR.") : tr("ההקלטות מנוהלות ב־Frigate.", "Recordings are managed in Frigate.")}</span></div>
        <select aria-label={tr("מקור ההקלטות", "Recording mode")} value={data.mode} disabled={locked || Boolean(pending)} onChange={e => { setFeedback(""); setPending(e.target.value); }}>
          <option value="external">{tr("מקליט חיצוני", "External NVR")}</option><option value="frigate">Frigate</option>
        </select>
      </div>
      {pending === "cap" || pending === "remove_original" ? null : pending ? <div role="group" aria-label={tr("אישור שינוי", "Confirm change")}>
        <p>{pending === "frigate" ? tr("להעביר את ההקלטה ל־Frigate ולהפעיל אותו?", "Switch to Frigate and start the recorder?") :
          pending === "external" ? tr("לעבור למקליט החיצוני? Frigate ייעצר. הזיהוי במצלמות שתלויות בו יושהה.", "Switch to the external NVR? Frigate will stop. Recognition on cameras that depend on Frigate will pause.") :
          tr("לעצור את Frigate? ההקלטה והזיהוי במצלמות שתלויות בו יושהו.", "Stop Frigate? Recording and recognition on cameras that depend on it will pause.")}</p>
        <div className="button-row">
          <button className="button primary" disabled={locked || (pending === "frigate" && !storage?.ready)} onClick={() => run(pending)}>{tr("אישור", "Confirm")}</button>
          <button className="button secondary" onClick={() => setPending("")}>{tr("ביטול", "Cancel")}</button>
        </div>
      </div> : !external && <div className="button-row">
        {stopNeeded ? <button className="button secondary" disabled={locked} onClick={() => { setFeedback(""); setPending("stop"); }}><Square />{tr("עצירת Frigate", "Stop Frigate")}</button> :
          <button className="button primary" disabled={locked || !storage?.ready} onClick={() => run("start")}><Play />{tr("הפעלת Frigate", "Start Frigate")}</button>}
        {data.running && !data.busy && <OpenFrigate tr={tr} />}
      </div>}
      {storage && <div className="setting-row"><div>
        <b>{storage.dedicated ? tr("דיסק הקלטות נפרד", "Dedicated recording disk") : tr("דיסק ההקלטות", "Recording disk")}</b>
        {storage.ready && <span>{tr("פנוי", "Free")} <bdi>{gib(storage.free_bytes)} / {gib(storage.total_bytes)} GiB</bdi></span>}
        <small>{tr("פנוי בדיסק המערכת", "System disk free")} <bdi>{gib(storage.root_free_bytes)} GiB</bdi></small>
        {!storage.dedicated && storage.ready && <small>{tr("ההקלטות חולקות מקום עם מערכת ההפעלה.", "Recordings share space with the operating system.")}</small>}
      </div></div>}
      <div className="setting-row"><div>
        <b>{tr("מגבלת אחסון ל־Frigate", "Frigate storage limit")}</b>
        <span>{data.cap_gb ? <bdi>{data.cap_gb.toLocaleString()} GB</bdi> : tr("טרם הוגדרה מגבלה מקומית", "No local limit set")}</span>
        {stopNeeded && <small>{tr("עצרו את Frigate כדי לשנות את המגבלה.", "Stop Frigate to set or increase the limit.")}</small>}
      </div>
        <button className="button secondary" disabled={locked || stopNeeded || Boolean(pending)} onClick={() => { setFeedback(""); setCapacity(""); setPending("cap"); }}>
          {data.cap_gb ? tr("הגדלת מגבלה", "Increase limit") : tr("הגדרת מגבלה", "Set limit")}
        </button>
      </div>
      {pending === "cap" && <div role="group" aria-label={tr("אישור מגבלת אחסון", "Confirm storage limit")}>
        <label className="simple-setting"><span>{tr("נפח כולל ב־GB", "Total capacity in GB")}</span>
          <input type="number" min={minCapacity} max="100000" step="1" placeholder="30" value={capacity} onChange={e => setCapacity(e.target.value)} />
        </label>
        <p>{tr("בשרת יוקצה שטח דיסק למגבלה שבחרתם. אפשר להגדיל אותה בהמשך. בעת ההגדרה הראשונה המדיה הקיימת תועתק והעותק המקורי יישמר. באחסון רשת הגדירו מכסה ב־NAS.", "The server reserves disk space for this limit. You can increase it later. At first setup, existing media is copied and the originals are retained. For network storage, set a quota on the NAS.")}</p>
        <div className="button-row">
          <button className="button primary" disabled={locked || stopNeeded || !validCapacity} onClick={() => run("cap")}>{tr("אישור הקצאה", "Confirm allocation")}</button>
          <button className="button secondary" onClick={() => setPending("")}>{tr("ביטול", "Cancel")}</button>
        </div>
      </div>}
      {data.previous_media_backup && <div className="setting-row"><div>
        <b>{tr("עותק מקור של המדיה", "Original media copy")}</b>
        <span>{tr("בדקו ניגון של הקלטה מלפני המעבר בדיסק המוגבל.", "Verify playback of a recording from before the move on the capped volume.")}</span>
        {pending === "remove_original" && <div role="group" aria-label={tr("אישור הסרת עותק המקור", "Confirm original-copy removal")}>
          <p>{tr("עותק המדיה שנשמר בעת המעבר יימחק לצמיתות.", "This permanently deletes the original media copy saved during migration.")}</p>
          <label><input type="checkbox" checked={playbackVerified} onChange={e => setPlaybackVerified(e.target.checked)} /> {tr("בדקתי ניגון מהנפח החדש.", "I verified playback on the new volume.")}</label>
          <div className="button-row">
            <button className="button danger" disabled={locked || !playbackVerified} onClick={() => run("remove_original")}>{tr("מחיקת עותק המקור לצמיתות", "Permanently delete original copy")}</button>
            <button className="button secondary" onClick={() => setPending("")}>{tr("ביטול", "Cancel")}</button>
          </div>
        </div>}
      </div>{pending !== "remove_original" && <button className="button secondary" disabled={locked || Boolean(pending)} onClick={() => { setFeedback(""); setPlaybackVerified(false); setPending("remove_original"); }}>
        {tr("הסרת עותק המקור", "Remove original copy")}</button>}</div>}
      {storage && !storage.ready && <p role="status">{reasons[storage.reason] || reasons.storage_unavailable}</p>}
      {data.busy && <small role="status">{tr("מעדכן את מצב המקליט…", "Updating recorder…")}</small>}
      {!data.busy && data.last_error && <div><p role="alert">{reasons[data.last_error] || tr("הפעולה האחרונה במקליט נכשלה. בדקו את האחסון ואת מצב Frigate בשרת.", "The last recorder action failed. Check recording storage and the Frigate service on the server.")}</p>
        <button className="button secondary" onClick={status.reload}><RefreshCw />{tr("רענון", "Refresh")}</button>
        {external && !pending && data.last_error === "faceid_reload_failed" &&
          <button className="button secondary" onClick={() => setPending("external")}>{tr("ניסיון נוסף להחלת מצב המקליט", "Retry recorder mode change")}</button>}
      </div>}
    </>}
    {feedback && <p role="alert">{feedback}</p>}
  </Panel>;
}

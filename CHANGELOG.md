## 7.10.3 - Camera and GPU recovery with Access1 per-grant receipts

- Integrate the 7.10.2 reader fix, camera supervision, inference watchdog, daily maintenance and optional GPU sharing with the 7.9.12 and 7.9.13 Access1 delivery path.
- Show degraded device, stalled recovery and unavailable GPU sharing in health. Bound stalled recovery restarts and validate replacement GPU sessions before restoring overlap.
- Preserve existing thresholds, three independent live frames, confirmed Access1 transactions, request deduplication and the optional per-grant setting. No change to physical output configuration.

## 7.10.2 - Faster entry from 7.9.11

- FaceID 7.9.5 to 7.9.11 on top of 7.10.1, in one source for both editions: faster checks of a person approaching a door, Access1 results and times for each visit, better gallery pictures and the timeline. The faster checks apply to a camera with fast recognition, required liveness and recognition on the GPU.
- After a video restart, a picture that could not be used kept a CPU core busy for up to a second. The camera now waits for the next picture; a new picture is still used at once.
- The Home Assistant receipts of 7.9.11 stay off by default. Standalone does not have them.
- Thresholds, three live pictures, liveness, models and door rules are those of 7.10.1, and so is the recovery without a person.

## 7.10.1 - Recovery without a person

- A camera whose video reader or checking task stops on an unexpected error starts again within 10 seconds. Before, it stayed off until a restart.
- A live model call that does not return for 15 seconds (30 for a whole uploaded or snapshot picture) restarts FaceID by itself, in both editions. Before, one such call silenced every camera while the health page reported no problem. The health page names the restart for a day and the log shows where the call was stuck.
- After a fault of the GPU, FaceID returns to it by itself: five minutes later at the earliest, only while nobody is being recognized, and once a day at most. The models are prepared beside the running ones. Until then the health page says that recognition runs slower. After such a return two cameras share the GPU again only after a restart.
- Expired history is removed every night at the backup hour, not only when FaceID starts.
- Standalone: the logs of FaceID, Frigate and the broker are limited to 5 files of 10 MB each.
- Setup asks about a nightly backup; the answer is on unless it is switched off. A site that finished setup keeps its choice.
- Two cameras share the GPU by default again, as in 7.9.4. `openvino_gpu_overlap: false` switches it off to compare.
- Recognition, thresholds, liveness, tracking and door rules are those of 7.10.0.

## 7.10.0 - One source for both editions

- FaceID 7.9.4 and the Access1 Standalone edition in one source. Recognition, thresholds, liveness, door rules and the Access1 connection are those of 7.9.4, which left the last four as they were in 7.6.21.
- Two cameras no longer share the GPU by themselves. `openvino_gpu_overlap` switches it on for a measurement; it is off by default.
- The review of recordings is offered only where FaceID uses Frigate.
## 7.9.13 - Optional delivery for each confirmed Access1 request

- Enable `access1_ha_each_grant` with an existing `access1_ha_receipts` binding to report each distinct verified Access1 grant immediately. This removes the 8-second camera and 30-second person notification windows and the extra reporting limit for continuous visits. Existing installations keep their original behavior by default.
- Native door claims, live evidence, final execution confirmation, scope and freshness checks still apply. The same request cannot be sent twice. Separate grants can occur during one visit. Only use this mode with an automation that checks the switch and avoids extending an active pulse.
- No changes to recognition thresholds or relay configuration. A notification is not confirmation of physical movement.

## 7.9.12 - Bounded Access1 result checks and visit deduplication

- The optional HA receipt bridge checks pending results sooner near short controller pulses and counts time spent waiting in the results queue. Only GET requests are repeated. Other requests keep the normal polling schedule.
- A verified terminal Access1 response is forwarded immediately after local checks and durable reservation. Pending, accepted, dispatched, unconfirmed and provisional authorization messages never operate a door. This version does not change the controller firmware, pulse duration or access policy.
- Suppress a second HA receipt for a continuous native visit, even when a track splits after the existing cooldown. Recheck the pairing, assignment, camera and permission after waiting. Report separate controller, local and HA delivery times in the add-on log.
- Existing installations retain their opt-in scope. No changes to recognition or liveness thresholds. Site-level automation and physical switch timing remain separate from this update.

## 7.9.11 - Optional Home Assistant receipts for Access1

- Off by default. The add-on option `access1_ha_receipts` accepts one exact camera and an ordered list of existing FaceID slugs, for example `entry:alice,bob`. A paired, assigned door and existing Access1 identity IDs are required.
- Listen for `faceid_access1_receipts_ready` on startup to verify the sender and pin the scope. Changing the door binding, pairing or membership requires verifying the new scope. Member numbers start at 1 in configured order.
- `faceid_access1_relay_confirmed` reports a current, matched Access1 output receipt after a native live request. No pending, replayed or generic mobile events. No images, names or credentials. Suppression windows are 8 seconds per camera and 30 seconds per member. No retries.
- A receipt does not prove physical passage. The add-on never calls a switch service. Event data alone is not authentication. Verify the originating HA context, scope, member, expiry and hardware interlocks before using any notification. No changes to recognition, liveness or Access1 policy.

## 7.9.10 - Entry image selection and GPU scheduling

- On fast GPU entry streams, prioritize a subject-bound liveness follow-up over routine pending detection. Existing handoffs, due continuity deadlines, deferred waiters and the number of priority turns stay in effect.
- Recheck the native-resolution search window after waiting for the GPU. If a full scan is due or input continuity is uncertain, search the whole scene. Never upscale a small face to satisfy liveness.
- Prefer a live, well-exposed, detailed native crop of the same identity for the gallery. Image ranking is independent of recognition, liveness and access decisions.
- No changes to thresholds, required samples, reader assignments, Access1 commands, relay timing or door permissions. A controller receipt measures report arrival only.

## 7.9.9 - Early entry frames and concurrent liveness

- A fast GPU entry stream with one approaching face can request one earlier check after an undersized frame. The early frame earns no liveness credit. Existing admission checks and GPU fairness limits remain in force.
- On a continuing single-face track with CPU-only liveness and GPU recognition, calculate raw liveness while embedding the same image. A single worker has no backlog. Consume only after association and guards on the same image, face, generation, sequence, session, track, decision and detector. Busy or unsupported systems use normal processing.
- Access1 event details distinguish first response and final report latency. Capture records first dispatch and execution reports when the controller supplies them. These are observation times, not physical door or pulse times. No new door requests, retries or polling changes.
- Recognition thresholds, minimum face size, required samples, permissions and models remain unchanged.
## 7.9.8 - Entry recognition and door diagnostics

- Fast required-liveness GPU streams can prioritize the last independent sample of a three-frame check. The short high-rate window continues for a single subject with pending evidence, for at most three seconds from the start of the track. A reset wakes on the next decoded frame and never restores old proof.
- Access1 identity checks avoid rebuilding the full person directory. Keep membership, identity file, mapping and fresh-stream checks at submission. Measure POST, subsequent wait and GET states separately without sending extra requests.
- Timeline details distinguish incomplete entry evidence, controller results and confirmed physical opening. Access1 details are admin-only and specific to the selected event. Improved narrow Home Assistant layouts.
- No changes to thresholds, required sample counts, door permissions, or replay policy. Physical opening requires separate confirmation. Existing records are not reclassified.

## 7.9.7 - A cleaner timeline on desktop and mobile

- The timeline fits the active hours by default. A single time cursor moves over a neutral activity strip. The event list and viewer share the available height on desktop.
- Short runs from the same camera with the same label and outcome use a neutral count. Open the count to inspect each event. Individual status indicators and direct Frigate playback remain available.
- Only nearby rows mount thumbnails. Scrubbing previews the time without loading images or video until selection.
- No changes to recognition, thresholds, access policy or stored events.

## 7.9.6 - Recognition timelines and direct event playback

- Browse a local calendar day or an individual person's confirmed sightings. Zoom from a day down to five minutes, drag to a time, and open grouped markers to inspect every event, including simultaneous detections.
- Green indicates an approved identity, yellow an unknown face and red a liveness block or, for administrators, an explicit denial on that exact Access1 event. Recognition does not establish that a door opened.
- Open the Frigate recording from the picture. Operators can assign a known or unknown event from its badge without enrolling a reference image or sending a door request.
- Day queries use the indexed event time, bounded pages and cancellable requests. Dragging does not load images or video. Recognition thresholds, model scheduling and access policy are unchanged.

## 7.9.5 - Intercom sampling and gallery visit history

- Wake a required-liveness GPU camera sooner on motion and wait for distinct decoded pictures during a short, single-person approach. Limit accelerated wakeups during continuous background movement. Skip model scheduling for faces that already fail the liveness size check.
- Prefer well-exposed, frontal gallery pictures. Recognition scores, thresholds, liveness, frame freshness and Access1 authorization are unchanged.
- Show the number of recognitions per visit. Administrators can review each Access1 response for that camera, identity and visit even after later detections. Relay activation and confirmed door opening remain separate.
- Update through Home Assistant with a backup. Check the camera feeds and door integration after restart. Recognition time depends on lighting, frame delivery and hardware.

## 7.9.4 - Tracking continuity and camera input checks

- Restore the local sampling budget when a new walker occupies the same position. Give a fresh candidate after a tracking interruption one bounded follow-up check. Identity evidence, liveness and admission checks remain independent.
- Show time from the start of the last uninterrupted series of usable faces alongside the full approach and confirmation times.
- Show the existing minimum live face size on cameras using required liveness. Reject undersized secure snapshots before scheduling model work and record the visible face size. Avoid an extra copy when hashing full-resolution frames.
- Link adjacent Frigate recording slots during review when the confirmation is next to an unmatched slot. Check each recording before labeling a passage. No automatic transfer of identity or review labels.
- Camera input resolution is managed in Frigate. This update does not change external camera configuration, liveness requirements, thresholds, or door permissions.

## 7.9.3 - Frigate recording review and passage accuracy

- Administrators can review Frigate person events or the retained recordings in short time slots from the recognition monitor. Compare same-camera recognition times, mark several people in one clip, count correct entries, misses and wrong identities, or exclude exits and duplicate passages. A missing match is a review candidate only. Counts are scoped to the selected source and period.
- Review labels follow audit retention. They do not train the gallery, trigger access requests or change recognition. Video is streamed on demand. No additional continuous reader or inference process is started.
- Open recordings from native FaceID activity by camera and time, including older long tracks. Save selected picture and confirmation timestamps separately. Personal history groups overlapping native tracks across visit IDs and preserves the original audit events.
- Record the real input source and measured face size on rejected frames. Setup flags low-resolution Frigate snapshot inputs. Camera trust, recognition thresholds, liveness requirements, GPU settings and door policies remain unchanged.
- Validate the complete gzip trailer before restoring a backup. The standalone version identifier remains unchanged.

## 7.9.2 - Merge overlapping tracks in SMART history

- Group overlapping confirmations for the same person, camera and visit before pagination, even when their start times differ by more than three seconds. An actual return after the overlap can still appear separately.
- Applies to retained events on read. Preserves raw records, corrections, night sampling, recognition settings and access controls.

## 7.9.1 - Separate passages and night approach sampling

- SMART person history and the recent route show returns to the same camera even during a quiet notification window. Consecutive confirmations within three seconds in the same visit stay together. The gallery, audit trail and access request deduplication keep their existing behavior.
- On local-only GPU cameras, a growing face below the night size requirement can briefly extend full-frame sampling. Rejected frames still clear all identity evidence. The extra checks stop after the bounded acquisition window.
- Recognition thresholds, night quality and size rules, model precision, liveness requirements and door policies are unchanged. Historical passages are read directly from retained events without a database migration.

## 7.9.0 - SMART live gallery and recognition monitor

- Start in a live recognition gallery with camera and identity filters, pause, compact view and bounded 480 px previews. The previous dashboard and all management tools remain available.
- Select a confirmed name to review its camera history, timestamps, event photos and recent sequence. Corrections override predictions and hide mismatched scores.
- Administrators can inspect existing stream tracks, reasons and elapsed times. Preview images are opt-in. Starting a two-minute walk test explicitly pauses FaceID access requests from that camera.
- Guided calibration shows verified sample counts, a comparison and a separate confirmation before applying a validated recommendation. Upgrading does not change recognition thresholds, liveness, models or door policies.

## 7.8.1 - Home Assistant live recognition pilot

- Allow the required-liveness path to schedule one bounded follow-up on the GPU after an eligible live observation. Two individual live checks, current frame admission and existing identity requirements still apply.
- For a distant, unambiguous local approach, retain one fresh successor during embedding. A split still clears all previous votes. A similarity reset can earn a single new retry without associating two identities.
- Queue Frigate snapshots with their parent event in a single transaction. Check current eligibility without scanning unrelated clip queues. Preserve delayed retries and recover durable jobs when the memory queue fills.
- Separate retention work from ordered history writes, check retained images in indexed batches and guard the finalizer against waiting for work that needs the same event lock.
- No recognition or camera thresholds, entry permissions, camera configuration, or installed detector models are changed. Frigate settings are site-specific and are never rewritten by this release. Recording and export remain under the operator's control.
- Back up before upgrading. Keep the 7.7.0 and 7.8.0 access precautions. Verify under representative load before using this pilot for physical entry.

## 7.8.0 - Home Assistant multi-camera recognition pilot

- Share GPU time between independent cameras. On eligible native FP16 devices a startup check compares synchronous outputs with a concurrent detector and an independent identity request. Unsupported configurations stay serial. A backend failure drains in-flight work before recovery.
- Give live work time during Frigate image fetches and pace recorded analysis briefly when the live queue is busy. Filter non-access frames before calculating embeddings. Retain the full set of competing faces for subject-bound evidence.
- Track one unambiguous local approach with focused checks at original pixel density between full scans. Resume full-frame detection on a miss or ambiguity and preserve the periodic full view. Use distance, pose and growth to time retries. No change to match thresholds, confirmations, liveness, door eligibility or Frigate settings.
- Health shows camera timing, coverage of first-quality measurements, evidence of distant or weak faces, queue delays, background pacing and GPU overlap. Diagnostic clocks never contribute identity evidence.
- Replay fixed video locally with the developer tool in docs/offline-replay.md. The optional INT8 comparison is offline only. No quantized model or calibration data is installed in the add-on.
- Back up before upgrading. This is a recognition pilot. Keep the 7.7.0 access precautions and verify field results before relying on it for entry. Access1 requires compatible camera-pool support and explicit per-camera approval. Roll back through the Home Assistant backup if needed.

## 7.7.0 - Home Assistant local recognition pilot

- Integrates the 7.6.21 HA test build. A new person taking a recognized person's place can start an independent event on the first qualifying image. Existing match thresholds and confirmation requirements stay in force.
- Includes the bounded history writer, protected gallery updates, staged restore, per-camera stream approval, camera profile recovery and updated health and setup pages.
- Back up the previous installation through Home Assistant before updating. Keep local-only cameras isolated from entry. Door integration requires compatible Access1 camera-pool support and explicit camera approval. Verify the mapping before enabling access.
- Pilot limitations: leave calibration recommendations unapplied pending replay validation across evidence resets. Avoid full restores and enrollment during the pilot. A queued request may still be processed when its approved stream disappears. Test access separately before production use.

## 7.6.21 - A restore that cannot be undone completely blocks until the restart (testing)

Only the restore changes. Recognition is the same as in 7.6.20. Needs the same Access1 update as 7.6.16.

- When a failed restore was undone on the disk but the people could not be read again, FaceID went on with the people of the backup and released the door requests. Now door requests and further restores wait until FaceID is restarted. The same holds when the undo is made by the next restore. Only files that could not go back may be tried again.
- Until that restart no change to a person is saved, and the page says why. Before, saving one photo could take reference photos out of use.
- An error while the people are read leaves the present ones in memory untouched.

## 7.6.20 - Somebody who stays is asked for once (testing)

Corrections from Codex's reviews of 7.6.18 and 7.6.19, which were never installed. The limits for a match, liveness and the three live pictures a door needs are unchanged. Needs the same Access1 update as 7.6.16.

Door requests:

- Two people close together get no name, and FaceID follows three faces at most. Such a person counted as gone after ten seconds, and a second door request could follow although they never left. Now a face without a name is looked at before somebody counts as gone: one face a second, after the recognition has had its picture, and only while somebody who asked is missing. It holds back a second request and never makes one. Who really left may ask again as before, whoever stays.

Door cameras:

- A lost Frigate stream, Frigate address or camera address is damage: door requests stop, the camera is named and its reader stays. Before, another stream could be taken or the reader was dropped.
- The stream Frigate names counts only for the permission it was asked for, not for one switched on meanwhile.
- A camera on Frigate gets door use only when the Frigate address is set.
- When Access1 holds a newer list and the disk is full at that moment, the refusal is saved as soon as that works again. The administrator's decision counts once it is saved.

Restore:

- A restore that fails at its very last step is undone too, also in memory. When even the undo fails, the page says that FaceID must be restarted.
- After a restore with history, door requests wait until FaceID is restarted, and another restore is refused until then. Before, two restores in a row could mix two sites.
- A database that is not FaceID's own is refused before anything changes.

## 7.6.19 - A backup is restored completely or not at all (testing)

Corrections from the second developer's review of 7.6.17, which was never installed. The limits for a match, liveness and the three live pictures a door needs are unchanged. Needs the same Access1 update as 7.6.16.

Backup and restore:

- A backup is unpacked and checked before anything changes. An error, a crash or a power cut during a restore leaves the state from before; an unfinished restore is undone at the next start. A file without a gallery, a damaged one or one from a newer FaceID is refused.
- Merging keeps this installation's event history and Access1 requests; before, the history was replaced at the next start. It adds only people and material that are not here yet, and the page names the people it left alone.
- The page says when FaceID must be restarted to finish a restore, and where the safety backup is (a merge needs none).
- Two backups made within one second are two files. A backup is written straight to the disk instead of through memory.

People and pictures:

- One damaged person folder no longer stops FaceID from starting. The person is left out, the folder stays, and the health page names it. Merging a backup brings that person back; the damaged folder is kept under `backups/damaged`.
- A reference photo counts only when photo, face data and list are all saved. A missing photo stays missing; another photo is never shown in its place.
- Repairing old double file names always ends. Two unknown faces saved in the same millisecond stay two.

Camera settings:

- A damaged camera settings file is never overwritten by a save. The health page offers to start over, with the damaged file kept aside; merging a backup brings the settings back too.
- Saving a camera repairs its own damaged entry, with door use off.
- A site file that does not mention a camera's video decoding leaves it as it is. A new export says so when a camera uses the general setting.
- A Frigate stream is saved only when Frigate confirms that it belongs to the camera.

Recognition and calibration:

- Calibration decides in the order of the pictures, as recognition does: the first person with enough matching pictures. Before, later pictures could hide a wrong name.
- When another known person takes exactly the place of a recognized one, their event opens with the picture that shows it, not with the next one. All evidence still starts from zero.
- The status request works for viewers and operators.

## 7.6.18 - A door camera keeps the approved Frigate stream (testing)

Three corrections from Codex's review of 7.6.17, which was never installed. Recognition, its limits, liveness, the three live pictures a door needs and the speed are unchanged. Needs the same Access1 update as 7.6.16. Cameras with a direct address are not affected by the first one.

- A door camera that reads a Frigate stream reads only the stream it had when it was switched on, also when Frigate names another one for that camera later. When Frigate no longer offers that stream, the camera has no video and the reason is shown; before, FaceID went over to another stream and kept the door permission. Choose a stream in setup and switch the camera on again. A Frigate that is out of reach for a while takes no reader away.
- Going over from pictures to a stream or back, and another Frigate server, need a new approval too.
- A door permission with an empty or malformed field stops door requests and names the camera, also after another camera was saved; before, Access1 got a shorter list and dropped the reader. Switching that camera off always works.
- When Access1 holds a newer list than FaceID, that stays so after a restart: only the administrator's next switch replaces it. That decision is kept after a restart too, and a refusal that was still on its way no longer undoes it.

## 7.6.17 - A door permission never comes back by itself (testing)

Corrections from Codex's review of 7.6.16, which was never installed. Recognition, its limits, liveness, the three live pictures a door needs and the speed are unchanged. Needs the same Access1 update as 7.6.16.

Door cameras:

- When Access1's permission was interrupted (an invalid or refused answer, requests switched off there, damaged camera settings), pictures and requests from before never count afterwards: three new live pictures are needed. A lost connection alone changes nothing.
- An undo in setup and a restored backup bring settings back, but no door permission: what is switched on or off now stays. After restoring onto a new installation every door camera is switched on by hand. Neither ends local-only recognition.
- Another Frigate stream for a camera ends its door use, like another address does, and returning to the old one does not bring it back. Setup takes only streams of that camera.
- One damaged camera entry stops door requests and names the camera; before, the camera silently disappeared from the list and Access1 dropped its reader. Saving that camera again repairs it.
- After a restore from an older state, only the administrator's next switch replaces the newer list in Access1, also when this computer's clock is behind.

Local-only cameras:

- A site file never ends local-only recognition; the import says so. An export holds the camera's own setting. A save that does not mention liveness keeps it.
- Somebody who takes a person's place is seen also while the delay after another person's recognition runs.

Calibration and settings:

- Only events with enough compared faces count towards the 100; the others are shown apart. A weaker setting may let in no stranger at all in the checked events.
- The recognition thresholds, the number of confirmations and the video delay check can be changed only by a verified administrator.

## 7.6.16 - A camera asks for a door only when you switch that on (testing)

From the reviews of 7.6.15 by the second developer and by Codex. Recognition, its limits, liveness, the three live pictures a door needs and the speed are unchanged. **Door requests need the Access1 update that takes the list of door cameras from FaceID; install it first.**

Door cameras:

- New switch per camera, off by default: "Use as Access1 door camera". Only an administrator can change it, and only while FaceID is connected to Access1; switching off always works. Access1 offers only these cameras for a reader. A door needs both.
- A local-only camera stays local whatever Access1 has stored. Before, assigning it to a reader in Access1 made it ask for a door. Making one a door camera asks for a confirmation; switching it off makes it local only again.
- Switching off stops queued requests and running checks at once. Off and on again, another camera address, another camera ID or a new pairing is a new door camera: Access1 asks for its reader again, also when all of it happened without a connection.
- An answer from Access1 that is incomplete, contradictory or unreadable stops door requests until a complete one arrives. Before, the previous list stayed in use. Without a connection the confirmed doors stay, and Access1 checks every request.
- Door requests also stop, with the reason shown, when requests are switched off in Access1, when it refuses the list, when FaceID was restored from an older backup than Access1 knows, or when the camera settings cannot be read.
- A request always names its assignment; a refused request no longer drops that.
- After the upgrade no camera opens a door until it is switched on here and picked again in Access1. The Access1 page lists the cameras that opened doors before.

Local-only cameras:

- Somebody who takes a recognized person's place without an empty picture in between gets an event of their own. Before, only door cameras noticed. It costs one face vector a second while a recognized person stays in view. The delay after a recognition does not hide the next person either.

Calibration:

- A setting is recommended only when it lets no more strangers through than the target, adds no wrong name, and is better than the present one. A weaker setting needs no wrong name at all. Otherwise the present settings stay.
- The page shows the counts and both settings side by side. It read fields the server does not send: it always showed 0 events and no wrong names.
- Applying needs 100 separate events with 30 known people and 30 strangers, and the server works the recommendation out again first.

## 7.6.15 - When somebody left, and which door request a sighting belongs to (testing)

For the person timeline of Access1 Standalone. Recognition, liveness, thresholds, tracking, door requests, speed and the Home Assistant edition are unchanged; FaceID runs no extra model and reads no database for this while it recognizes people.

- An Access1 that asks `POST /access1/v1/sightings` with the header `X-Access1-Sightings: 2` gets two more fields per sighting. Every other Access1 gets exactly the answer of 7.6.14.
- `door_event_id`: the ID of the door request this recognition makes, if it makes one. It is calculated the same way as the request's own ID, in one place. One visit can have several requests: somebody back after five seconds may ask again, but their visit still counts as one until they were gone for ten seconds.
- `last_seen`: the last picture that clearly showed this person, checked once a second. It is never the end of the ten-second wait. Somebody who only walks past has the time of the recognition.
- `last_seen` is null while the person is there and until ten seconds later, and when nobody knows: lost video, a restart, a stopped camera, crossing faces, a Frigate camera, and sightings from before 7.6.15.
- Each sighting has its own time: camera 2, camera 3 and camera 2 again within ten seconds are three sightings, and the first one ends where it ended.
- Known limit: a photo of the same person, held in exactly their place without one picture in between that shows no face, counts as that person until it is taken away. It cannot open a door. Telling them apart would need a liveness check of every later picture.

## 7.6.14 - No useful photo is lost (testing)

Contains everything in 7.6.13. Recognition, liveness, thresholds, the three live pictures a door needs, door requests and speed are unchanged.

Reference photos:

- FaceID never deletes a reference photo by itself. Photos that are set aside stay until a person deletes them. Before, only the newest ten were kept: adding photos above the limit, lowering the limit, the clean-up and "set aside" in the learning page each deleted older ones for good.
- At least three photos of every camera stay in use when photos go over the limit or a clean-up runs. The match score is the average of a person's three closest photos, and those normally come from the same camera. Photos without a camera count as one group. With many cameras a person may go over the limit.
- The clean-up starts at 0.90 instead of 0.65. Good photos of one person from one camera are often more than 0.65 alike, so the old value removed the photos recognition needs.
- Only the same image file counts as a copy; pictures that look alike do not. The preview shows exactly what will happen, and changing the slider asks for a new preview.
- A full disk or a power cut while a photo is set aside or restored loses nothing.
- The settings `trimmed_keep` and `dedupe_threshold` no longer do anything. Saved options stay valid.

Which photos are missing:

- The learning page shows, for every person, how many photos are in use from each camera that opens a door in Access1, and which door cameras have fewer than three.
- Suggestions look first at door and other cameras with fewer than three photos, take turns between cameras, and offer up to three photos per camera instead of one. The match they need (0.55) and your approval of each photo are unchanged.

## 7.6.13 - Nothing repeats, nothing lingers, door changes arrive at once (testing)

Corrections from Codex's review of 7.6.12, and Access1's door list by message instead of every 10 seconds. Recognition, liveness, thresholds, the three live pictures a door needs and the speed are unchanged. Works with today's Access1; the messages need the Access1 update that sends them.

Door requests:

- What may wait is read first; whether the person is still there is checked last, right before the request leaves. Before, somebody could leave during the last read of their identity.
- Start-up and pairing go into service the same way: request journal, door claims, then Access1's own door list. Until all three are there nothing is asked and no claim is taken; who still stands at the door then is checked anew. Pairing used to skip the claims until the next restart.
- After every start FaceID waits for a fresh door list. A camera taken off a door cannot come back through a list that could not be saved. The saved list still makes liveness mandatory.
- A camera moved to another door starts counting again: pictures taken for the old door never count for the new one. The request names the assignment (when Access1 sends one) and Access1 compares it.
- A queued request is never sent to another Access1 after pairing anew.
- A request that was not sent takes back only its own entry; it could end an older request of the same visit. Two requests of one visit cannot both hold the door.
- HTTP 401 and 422 are final at once. A refused credential stops requests until Access1 accepts it again; a lost connection does not.
- A final result is never shown as pending again.

After a restart, an upgrade or a lost request journal:

- A face that looks down or is not recognized yet still counts as the person from before, also when they are recognized much later.
- A portrait of an enrolled person in view no longer keeps that person from the door.
- Requests of 7.6.10 and 7.6.11 give their claims back once, whatever their age. Valid video ends them within seconds when the person is gone.
- A damaged journal is set aside and a new one started. Whoever is in view during a camera's first ten seconds then asks after leaving; nobody else is held up.

Door list:

- Access1 tells FaceID when a camera's door changes; FaceID then fetches the list at once. Without changes it asks every six hours. With an Access1 that does not send messages it asks every 10 seconds as before. After a failure it tries again after 2, 5, 15, 30 and then every 60 seconds.
- The Access1 page says when door requests have to wait, and stops asking while it is hidden.

History:

- No more than 128 recognitions wait to be saved. Beyond that the pictures are let go and the text record is kept.
- Every waiting picture counts towards the 64 MB limit.
- A deleted person's picture cannot come back when it was just being written.
- Restoring a backup keeps the newer results, and claims that have ended stay ended.
- Frigate's messages never wait for the history. An event it cannot answer for is asked again for up to ten seconds, and is never taken as new because a read failed.

## 7.6.12 - Each camera on its own, every request checked last (testing)

Reliability release from Codex's review of 7.6.11. Recognition, liveness, thresholds, the three live pictures a door needs, and every door rule are unchanged; spoof results and identity dips still restart the count.

- Each camera starts its checks on its own. One shared lock let a slow history read for one camera hold up the wake-ups of every other camera. The history read for a Frigate event now waits at most one second (before: up to ten, behind the history writer), and a camera's settings are checked before the history is read.
- A request is checked again right before it leaves: the person still in view, the camera still on a door, the same person and connection, the evidence not expired. Until now a camera stream request was checked only before the waits for the journal and the walk test.
- The request journal waits at most the request's own time in all, and always gives its lock back. Before, it could wait twice as long, and one failed setting left every later request waiting.
- Somebody who asked for a door keeps that request after a restart until FaceID sees them gone. 7.6.11 kept it for one minute; a restart or lost video never proves somebody left. Requests wait until the journal and these claims are back.
- Rows that 7.6.10 writes after a rollback are copied on the next start.
- Backups include the request journal, copied the safe way like the history. A restored journal keeps the requests made since the backup; none is sent again.
- Deleting a person finishes after an interruption, and writes still queued for that person's events can no longer bring them back.
- The door camera list is saved before it is used. If saving fails, a camera Access1 took off a door stops at once, a new one waits, and the save is tried again. A failure no longer stops the list updates until a restart.
- The history writer has real limits: final records (2,000 waiting) and pictures (64 MB waiting). A recognition beyond them is counted and logged; a recognition's rows outrank its picture. The health page shows losses and the slowest write of the last minute.
- The picture of a recognition is written before the event is locked, so a slow disk no longer holds up the person's event. The "already at the door" and "request failed" notes are written through the history queue.
- Captures record the stream frame (generation and sequence) of every liveness and identity result.
- Removed: the full-precision liveness comparison of 7.6.11 and its model. It stays a Test Lab tool.

## 7.6.11 - A busy history never stops a door check (testing)

On 17 Dec 2026 the history database was locked for about two minutes: recognition froze for 13 s and ten people at cameras 2 and 3 were never checked. Recognition, its limits, liveness, the three live pictures a door needs and every door rule are unchanged.

- Access1 requests have their own small database (access1-requests.db). The request is still reserved once under its fixed ID before it is sent, so it is never sent twice, and the wait for it is bounded by the request's own deadline. 7.6.10's records are copied once at the first start and left in place for a rollback; until the copy is done nothing is sent.
- History is written by one ordered writer that recognition never waits for. A full queue merges or drops intermediate details (counted) but always keeps a recognition's own records. A locked database is retried for up to a minute. Before, a full queue stopped recognition, and saving a recognition first waited for the whole queue while holding the event.
- A wake-up no longer depends on the history: when it cannot answer, a wake-up from a picture taken since start-up counts as new; anything else is skipped, never repeated. Before, the wake-up ended and nobody was checked.
- Pages answer "history busy, try again" instead of an error; the health check keeps answering and says so.
- Somebody still standing at the door after a restart is not asked for again: requests from the last minute keep their door claim until the person was away for ten seconds. Until now that was only in memory.
- During a photo or screen attempt the rejected face's picture is saved at most once a second, instead of with every picture.
- The full-precision liveness model scores the same faces beside the current one and both scores go to captures. It never decides; the current model alone does.
- The health page and captures show the history writer: waiting, merged, dropped, retried and failed writes.
- The job dispatcher and the finalizer keep running after a round that met a locked history. Before, one such moment stopped them until a restart: queued snapshot jobs waited and ended events stayed open.

## 7.6.10 - Only door cameras ask for a door (testing)

Update Access1 first (Standalone r32, HA add-on 234). FaceID now needs its list of door cameras; without it no door request is sent.

- Access1 alone decides which cameras open doors. A recognition on any other camera is checked for liveness and kept for the history and Camera Path, but no request is made. Before, it was sent and refused. Until the first valid list arrives no camera asks; while Access1 is out of reach the last list of the same pairing stays; a new pairing starts without one. A missing or wrong list is shown on the Access1 page.
- Camera Path shows somebody who left and came back within five minutes, on cameras woken by FaceID. A visit ends after ten seconds of video without the person. Turning away for a moment, standing there for long, or lost video does not start another one; after five minutes without video the next sighting counts as new. The history and notifications group as before.
- The picture of the recognition stays, with its time. The clearer one of 7.6.9 is kept beside it and shown first; the event window shows either. Both are deleted together.
- A door result is no longer shown as unconfirmed while the door command is still being carried out. FaceID asks again until Access1 has the answer, for up to eight seconds.
- A capture and the log say why the same person could ask again: away for ten seconds, an empty door area, or a request that was never sent.
- Not changed: recognition, its limits, liveness, the three live pictures a door needs, the ten-second rule and the speed.

## 7.6.9 - A clearer picture of the person (testing)

On cameras woken by FaceID, for a recognized person. The picture in the history showed the moment of recognition, when the face is still small.

- After the door request FaceID goes on looking for a clearer picture while the person comes closer. It uses the look it already takes once a second, so there is no extra work for the graphics chip, and only pictures that surely show the same person. The clearest one replaces the first picture once: two seconds after the person left, or after about ten seconds in view.
- A picture is clearer when the face shows more detail and looks more towards the camera. Small and motion-blurred faces lose.
- The browser kept the first picture of an event for a day and did not show a later one. It now loads the picture again when it changes.
- Not changed: recognition, liveness, the door request and its timing. Notifications still carry the first picture. Local-only cameras, cameras woken by Frigate and people who were not recognized keep their pictures as before.

## 7.6.8 - Whoever stands at the door gets their turn (testing)

On cameras woken by FaceID. Found with a poster, a queue and random door situations:

- A face that is always in view no longer uses up the door. Access1 was asked once per person until the door area showed no face at all for two seconds; with a poster or a guard in view that moment never came, and everybody's door request worked only once. A person who was out of view for 10 seconds may now ask again, whoever else is still there. Access1 itself refuses a repeated request within 10 seconds.
- The next person in a queue is seen the moment the first one leaves. Somebody hidden right behind a recognized person was taken for that person, for as long as their face stayed visible. While a recognized person is in view, the face is now compared once a second; somebody else gets an event of their own, a stranger after two clear pictures.
- Somebody may try right after another person failed the liveness check. The newcomer in the same place stood in an event that already had a name and was never asked for.
- Fixes 7.6.7: after 30 seconds in view a waiting person could fall back to the old, slower sampler.
- An event that is renewed because a face stays in view keeps its newest 64 details instead of two more every second.
- Not changed: three live pictures of the same person for every request, one request while the person stays, also when they look away for a moment, and an empty door area still frees everybody after two seconds. A longer time without video never counts as having left; a short hiccup no longer restarts those two seconds.

## 7.6.7 - One loop: FaceID starts on the first picture (testing)

- Fixes a delay that came with 7.6.3: on cameras woken by FaceID, a face had to be in almost the same place in two checks half a second apart before anything started. A walking face is not, so FaceID woke only when the person nearly stopped, 2.2 seconds after the face was first visible in 31 recorded walks. The first picture with a face now opens the event, and a walking person keeps it, also beside somebody else.
- One loop: the pictures of these checks are also the samples. Until the person is recognized there are up to six per second, as many as before; after ten seconds without a result, and after recognition, the normal two.
- While one person is being recognized, the detector searches a square around the face at the camera's own resolution, about a fifth of the work, and the whole picture twice a second as before. A followed face that one of the two does not show is searched in the other at once. With real faces 64 pixels wide, the whole picture showed 4 of 10 and the square all of them. If the square cannot be prepared on a device, every check searches the whole picture.
- Saving the picture, the history and the messages no longer holds the next picture, so a slow disk or a busy Access1 does not delay a second person at the door.
- The history database stays open while it is being written. SQLite waited for the disk after every single write (40 ms on an N100), also during a door request. It closes a few seconds after the last write. Restoring a backup first removes rows the old database had not merged yet.
- Somebody who takes the place of a recognized person is recognized too, also when the first person waited there for a while. Access1 is still asked once per person until the door area was empty.
- A face that only one check saw still leaves no history row.
- Not changed: the three live pictures of the same person a door needs, the recognition limits, the liveness model and the strict video delay check. Local-only cameras keep their own pace.

## 7.6.6 - One event per visit, and a lighter processor load (testing)

- The wake-up box moves with the face on every sample instead of once a second. A walking person no longer leaves it, so the evidence does not start over and no second event opens.
- One row per visit: on cameras woken by FaceID a face outside the box no longer opens its own event; on other cameras a camera track of the person just recognized joins that visit. A short video restart keeps the open event and only starts its evidence over.
- A door request that was blocked before it was sent, because the video had just changed, is asked again at once with new live pictures. A request that was sent, accepted or denied is never repeated.
- The processor sleeps while the Intel GPU works (`GPU_QUEUE_THROTTLE=LOW`). On an N100 a face detection takes the same 82 ms and uses 3.5 ms of processor time instead of 82.
- The video readers use a 1 MB pipe and wait less for busy Python threads. On an N100 under full load the lab reader went from 5.7 to 8.3 pictures per second.
- The strict video delay check stays the default. No changes to identity, liveness or the three live samples a door needs.

## 7.6.5 - Door request before saving (testing)

- Fixes 7.6.3/7.6.4: on a camera linked to a door, a recognized person often got no Access1 request. FaceID named the person at two samples and then saved the picture, history and messages before taking the third live sample Access1 needs. The door request now goes first and saving follows.
- A person is still recognized at two samples. If the live proof does not complete within 2 seconds, or the person leaves, the recognition is saved and announced anyway.
- The event window says why no door request was sent: not enough live pictures, or the request could not be queued. "Denied" appears only when Access1 was asked. A camera on no door says so when Access1 sends its door list.
- The strict video delay check stays on by default, with its switch in Settings. No changes to identity or liveness thresholds.

## 7.6.4 - 7.6.3 with the Access1 Standalone edition (testing)

- One source for the Home Assistant add-on 7.6.4 and FaceID Standalone 7.6.4-s6.0 (Access1 sign-in, network camera search, recorder profiles and Access1 Camera Path).
- Over the per-person photo limit, the photo most similar to all others (a near-duplicate) is set aside again, so night, IR and side-angle references stay. The photo just added is still never the one set aside.
- The event list labels again show "more people at the door" and "a request was already sent for this person".
- When an Access1 request could not be queued, the person's door claim is released, so a later event can still ask.
- Camera names longer than 80 characters get distinct event IDs.
- Access1 Camera Path sightings from a stream still need confirmed liveness for that person.
- Standalone has no Home Assistant roles and no messaging bots; the add-on keeps both, off by default.
- Liveness follows each camera's setting (advisory by default); Access1 requests always require confirmed liveness. No changes to identity thresholds, required confirmations or liveness thresholds.

## 7.6.3 - Local recognition continuity and bounded retry (testing)

- A camera with a single local GPU subject can request one quick replacement after a rejected follow-up. The rejected frame clears previous votes. The retry must earn its own match and confirmation on different frames.
- For an uninterrupted local approach, the first matching image after an uncertain initial view can serve as a one-turn tracking reference for the next clear frame. It requires strong direct similarity, plausible motion and no competing track. It never changes the original prototype or combines different tracks.
- A fast change of scale can preserve the start time only when both parts of a continuous motion path pass independently. This recovery restarts identity collection.
- Timing logs distinguish night image rejection reasons, track association outcomes, evidence resets and retries. Local session timelines distinguish identity observations from liveness checks.
- No changes to gallery thresholds, required confirmations, entry decisions, camera trust or liveness settings.

## 7.6.2 - Night recognition and approach continuity (testing)

- Local-only native recognition can evaluate a single well-lit, sharp face below the night size limit. It must meet strict image quality and pose checks and the larger of 32 px and the camera's daytime minimum. Resources shows the conditional floor. Other sources, shadow mode and entry decisions keep their previous rules.
- A local camera awaiting a second match can retain one fresh frame during GPU contention. It must follow the previous frame in the same stream. An expired frame falls back to the latest image at scheduling, and a retained frame that expires during processing cannot confirm a match.
- A continuous approach can keep its original start time through a low-quality sample or a gradual turn. That recovery discards earlier identity evidence and requires a new match sequence. Time gaps, conflicting motion and ambiguous subjects remain separate.
- GPU scheduling favors real follow-ups and urgent pending work while keeping overdue scans and fairness limits. Optional timing diagnostics show frame size, the active night rule, retained frames and reasons for track splits.
- No changes to identity thresholds, required confirmations, site configuration, liveness settings or access outputs.

## 7.6.1 - Approach continuity and GPU scheduling (testing)

- A lone approaching face on a local-only GPU camera can keep one visit when the original motion check rejects a scale change. Small, time-aligned preview crops must show a continuous, unambiguous path. A gap or uncertain path still starts a separate sighting.
- This recovery keeps the visit clock only. Identity evidence restarts before the next sample is admitted. No earlier vote or preview can count toward recognition. Existing frame, track, quality, liveness and access rules remain in force.
- Health retains time from first detection and shows time from the last renewed association for visits that restarted evidence. The first matching vote and fixed quality clocks stay separate.
- An urgent local GPU detection can finish its paired embedding in one bounded turn. A local motion hint can move ahead of an ordinary idle scan once. Overdue scans, live reservations and deferred work keep their safeguards.
- No changes to camera settings, gallery, access permissions or site trust.

## 7.6.0 - Per-camera local scheduling and reviewed reference photos (testing)

- A local GPU camera uses the size of the first matching face from up to 16 independent confirmed visits to time a short burst. After three visits it aims just before the median first match. A fast approach can trigger an earlier burst. These in-memory hints reset on restart or resolution change and never count as identity evidence.
- A real identity follow-up takes priority over a speculative embedding, subject to continuity and existing fairness limits. A waiting camera can use a fresh decoded frame immediately. Duplicate, stale and replay checks remain in place.
- Health keeps both previous frame clocks and adds time from the first matching vote to confirmation for the same identity. The fixed 64 px quality clock remains independent of scheduling.
- A continuous motion path can keep a lone distant walker in one event before the first match. Incompatible tracking identities reset local evidence. Reappearance in a settled box requires fresh samples and same-person confirmations still group into visits.
- Controlled learning offers on-demand angle coverage and up to three local camera suggestions per person. Background inference yields to live work. Only explicit approval of the selected image can add a reference. Duplicate, evidence, person, quality and match checks apply.
- No site settings, identity thresholds, camera trust, liveness settings or access outputs are changed by this upgrade.

## 7.5.9 - Adaptive local recognition and approach timing (testing)

- For an isolated local GPU camera, the face size in pixels, growth, sharpness, pose and quality tune the short burst. After two weak or distant samples without rapid growth or a pending vote, return to the configured sampling rate. Keep processing usable images at any distance.
- The first clear face can request priority for embedding and a fast follow-up even after the initial burst expires. Existing continuity deadlines, waiting-camera fairness and pending confirmations remain in effect.
- Health shows per-camera median, P95 and coverage for first detection and first clear associated frame to confirmation. Both clocks start at server frame arrival. A sole continuous in-zone detection can precede wake-up. Only timing carries forward. Clear means usable, at least 64 px, score at least 0.60 and passing existing sharpness and pose checks. Missing quality samples are excluded. The previous wake-up metric remains in the API.
- No changes to identity thresholds, independent confirmation samples, liveness policy, model precision, camera trust or access outputs.

## 7.5.8 - Local walker continuity and GPU confirmation priority (testing)

- A local GPU camera can follow a lone walker across a gap between detections using a short in-memory sequence of small grayscale previews. Ambiguity, missing frames, competing tracks or an inconsistent endpoint prevent recovery.
- Previews only establish motion. The original embedding similarity and uniqueness checks must agree. A mismatch resets the previous evidence. No decisions are combined across events or cameras.
- The first qualifying local identity vote can request one priority follow-up. Continuity deadlines go first, a deferred waiter prevents consecutive bypasses, and routine scans yield their embedding reservation to a waiting follow-up.
- Local timing logs distinguish motion outcomes and priority requests. Recognition thresholds, distinct sample requirements, model resolution, FP16 selection, liveness settings and access outputs are unchanged.

## 7.5.7 - Faster local acquisition and detector processing (testing)

- Local GPU trials check a small motion preview every 125 ms after the first eligible wake-up, bounded by the regular idle scan. The preview can only schedule full detection.
- Native OpenVINO reuses a synchronous detector request and avoids a redundant output copy. Live GPU SCRFD decodes boxes and landmarks only for anchors meeting the original threshold, preserving order, resolution, weights, NMS and finite checks.
- Local starts read committed event status from WAL outside the history writer lock. Replay and freshness checks remain in force.
- Trace first associated frame arrival and first attempt separately relative to the trigger frame. Log rejection counts when local timing diagnostics are enabled.
- No automatic changes to liveness, identity thresholds, evidence requirements or access outputs.

## 7.5.6 - Local camera scheduling and visit reporting (testing)

- Schedule both faces of a two-person local GPU frame in one bounded embedding turn. Preserve individual identity, quality, overlap and freshness checks.
- Give a pending confirmation near the existing frame-gap deadline one chance to advance. Never transfer evidence across a stale gap. Retry delayed local starts only on fresh frames.
- Group repeated independently confirmed local identities per camera and person into one visible visit and one latency sample. Keep all raw audit rows. Clear grouping after verified absence or a short timeout.
- Queue local history inserts and local final evidence on the existing ordered writer. Measure event lock, replay lookup, writer queue and database insert separately. Preserve finalization order.
- Block post-event automation and person-state publication for isolated trials. Access-enabled recognition, model precision, matching thresholds and liveness policy are unchanged.

## 7.5.5 - Local recognition continuity (testing)

- A sole moving face in native local-only mode can keep its sighting past an unrelated held track. The existing motion check must uniquely agree. Multiple plausible predecessors, crossings and stale frames cannot use this recovery.
- Unassigned direct local observations no longer spawn a parallel camera-only identity. Regular Frigate and access-enabled processing are unchanged.
- Give only the matching first embedding up to 30 ms to begin after a local GPU detection. A queued live request can be deferred by at most one paired turn. Normal aging still applies between turns.
- Keep existing quality, distinct-frame, identity and local-only isolation rules. Validate on site before treating this build as production.

## 7.5.4 — Faster local GPU confirmation (testing)

- When a native local-only camera uses GPU decoding and GPU inference, sample up to three follow-up frames at 6 Hz within 1.25 seconds of opening a track. The burst stops on decision or loss of the face. Acquisition, CPU fallback and normal access policies keep their existing rates.
- Give pending confirmation a short lead on the shared engine. Older work regains priority and overdue wake-ups retain their fairness limit. A handoff of at most 30 ms lets a detected face reach embedding before idle scans. Model calls remain serialized.
- Check reader readiness without analyzing the scene twice. Resolve the profile and its revision from a single fresh read. Show model wait and compute time per usable local frame separately from end-to-end recognition in Health.
- Keep the existing model, precision, quality, replay, multi-person association and identity thresholds. Local-only results stay isolated from entry and MQTT.

## 7.5.3 — Same-frame local recognition (testing)

- In local-only native trials, pass the original trigger frame and its detections to the existing identity pipeline. The watcher owns sampling and refreshes the face box on each detection. This avoids a second detector pass against a later image.
- Track one moving face with the existing motion model. Keep multi-person ambiguity checks, duplicate rejection, quality checks and repeated identity confirmation. Local recognition timing includes detection from the triggering frame's arrival.
- Normal recognition and access policies are unchanged.

## 7.5.2 — Local recognition trial (testing)

- Add an explicit per-camera local-only setting for recognition measurements. Native observation begins on the first eligible face, including separate tracks for multiple people. Identity consensus, quality, freshness and association checks still apply.
- This mode skips liveness and retains results locally. It suppresses Access1 requests, guest verification, MQTT recognition and external recognition notifications. Select required liveness to leave this mode. Existing modes retain their policies.
- Includes the third native reader fix from 7.5.1.

## 7.5.1 — Third native stream (testing)

- Fix a reader limit that left the third configured native camera waiting for capacity after preview. The dedicated native reader pool now follows the same three-camera limit as camera settings. The ordinary pool retains its two-observation limit.
- Exercise concurrent leases, rejection without displacement and replacement after release using the production pool. Liveness, identity thresholds and access policies are unchanged.

## 7.5.0 — Adaptive recognition and per-camera timing (testing)

- Reduce native detector work to one check per second after two seconds of continuously empty frames. A small local motion preview can bring detection forward within the configured rate. Motion alone never proves a face, presence or absence. The stream remains open.
- End stale tracks after a scheduling gap. Skip expensive inference for frames predating every eligible session while preserving replay checks, subject association, freshness and all liveness thresholds.
- Allow up to three configured native/shadow cameras. Additional cameras require explicit setup. Existing readers retain priority when restoring over-capacity configurations.
- Show effective GPU precision and native confirmation latency by camera, separated from MQTT and archived work. Use the median and nearest-rank P95. Measurements begin at session creation, excluding earlier approach and wake-up time.
- Clarify that the Intel RC6 metric is time outside deep sleep across the whole GPU. It cannot establish saturation or attribute usage to Frigate. Per-process render and decoder counters remain separate.
- Preserve GPU inference, CPU liveness, per-camera decoding choices and access safeguards. Confirm site performance after installation with real walks.

## 7.4.1 — Complete reviewed package integration (testing)

- Integrate the remaining implemented Claude 7.3.1 features while preserving bots, roles, archival recognition, event rearming and all live Access1 proof requirements. FP16 remains the default on supported GPUs.
- Track up to three native-source people independently, require unique spatial association and reject overlapping evidence. Suppress repeat access requests until continuous trusted empty frames; missing, stale, malformed or interrupted frames cannot release claims.
- Support standalone direct cameras without configured Frigate/MQTT. Add setup readiness, explicit incomplete-setup acknowledgement, diagnostic outcomes and expiring 1h/24h shadow mode. Camera configuration changes invalidate prior walk-test proof.
- Group recognition history into visits with counts, preserve corrections and date filters, and move initial history I/O outside stream session locks. Use SQLite WAL synchronous=NORMAL for audit history: newest committed history can be lost after a power failure; Access1 authorization durability and proof checks remain unchanged.
- Bound optional reader drift following to 25ms/s while preserving strict default. Include actual decoder, both reader pools, scheduler blocker and effective precision in sanitized diagnostics.
- Refresh camera identity on known source ownership changes, requiring review of its Access1 mapping. Preserve first-upgrade identities and handle unavailable catalogues conservatively.
- Fix package integration defects around singleton matching, crossing tracks, scheduler/disconnection gaps, invalid face boxes, deferred receipts, duplicate-access history and setup proof wiring.
- Automated validation does not establish site recognition accuracy, GPU performance or physical Access1 operation. Install as a testing release and validate on the NUC.

## 7.4.0 — Reviewed performance integration

- Selectively integrate Claude 7.3.1 performance work onto 7.0.2; preserve existing bots, roles, archival recognition, event rearming, native admission checks, and per-frame detection reuse.
- Schedule recognition before native wake-up work, with bounded wake-up yielding, FIFO ordering within classes, and expiring low-priority shadow work. Expose bounded per-camera scheduler timing in engine health.
- Release redundant ONNX Runtime model sessions after native OpenVINO warmup; reload the same CPU-tuned sessions only on fallback. Invalidate old evidence/callbacks and keep failed reloads retryable.
- Default GPU precision is f16 on FP16-capable hardware, as requested. GPUs without FP16 stay in f32; runtime failure retries the same GPU in f32 before CPU fallback. Set `openvino_gpu_precision: f32` to override. Site accuracy/latency still require validation.
- Reject non-finite OpenVINO outputs during normal inference, not only warmup.
- Allow CPU liveness beside native GPU inference while retaining one PAD mutex across GPU/CPU transitions. Existing liveness thresholds, frame counts and Access1 proof requirements remain unchanged.
- Bound Access1 SQLite write-lock waiting by evidence validity and report `database_busy` without sending a request. Keep existing final evidence revalidation and database durability.
- Correct scheduler deadline admission and cross-backend PAD concurrency issues found during integration review.
- This is a testing release. Package multiperson/absence claims, optional Frigate/MQTT startup, visit grouping and alternate UI/setup are not imported. See `docs/CLAUDE-7.3.1-REVIEW.md` for rationale and scope.

## 7.0.2 — 2026-12-10 (testing)

- Preserve native Frigate detect-frame pixels in live snapshot requests instead of inheriting the configured display-image height. No upscaling and no camera source changes.
- Recover from early unusable subject anchors with paced, bounded retries. Waiting for an anchor no longer exhausts the live sample budget; repeated identical rejected crops do not repeat model inference. Anchors still contribute zero liveness evidence.
- Keep the original subject/freshness guard through the Access1 queue and revalidate it immediately before submission, together with expiry, connector and mappings. An event ending or changing while queued cannot authorize entry using frozen flags.
- Make PAD fail closed on invalid thresholds and malformed face boxes; only actual visible face pixels count toward the unchanged 64px minimum. Report live/spoof/unavailable sample progress accurately without weakening consensus.
- Add regression coverage and run the actual pinned PAD model in the packaged add-on check. Preserve the model, threshold, RGB preprocessing, three-frame automatic-entry minimum and rejection of archived evidence.
- Correct the displayed UI version to use the package version. Retain the 7.0.1 image-delivery improvements.
- DoorBell's previous spoof classification is not overridden. Real-person accuracy, live recognition and physical entry require verification after installation; genuinely small native faces still require better camera input.

## 7.0.1 — 2026-12-10 (testing)

- Load small activity thumbnails in queues and compact event lists while retaining the original evidence for inspection and larger views. Cache generated thumbnails with bounded memory and refresh them when the original evidence changes.
- Coalesce concurrent requests for missing evidence and isolate slow upstream image retrieval from cached-image delivery. Preserve authorization, event existence checks and private response handling.
- Give the selected Home image high loading priority and clear loading feedback; a newly selected event cannot display the previous event's photo.
- Bound background visual refreshes to once per second during continuous recognition writes. Recognition alerts retain their immediate delivery path.
- Keep recognition models, thresholds, camera sources, liveness policy and Access1 authorization unchanged. Actual-site speed improvements require verification after installation.

## 7.0.0 — 2026-12-10 (testing)

- Reorganize daily use into Home, Activity, People and Cameras with a restrained graphite/turquoise Hebrew interface inspired by HOMEii Analytics. Keep service tools, hardware details, calibration and existing links reachable through settings and contextual advanced options.
- Replace the multi-page installation/test flow with one camera journey: purpose, actual image confirmation, then a short recognition check. Preserve saved security and source settings. Walk-test results belong to their specific camera/session; archived and pre-test events cannot claim success. Concurrent checks and stale stop requests are rejected, and queued Access1 delivery is inhibited during the test.
- Separate ordinary camera recognition and unknown review from fresh, subject-bound Access1 authorization. A successful identity match no longer waits for the access pipeline. Live-only identity scores, three fresh liveness samples, subject attribution and duplicate guards remain required for stream access.
- Recover from temporary anchor processing failures and decoder-capacity exhaustion. Reconcile verified-ended Frigate events after MQTT gaps and allow strictly subject-checked archive recognition without authorizing access. Retry unavailable archive metadata rather than permanently losing the event.
- Reject ambiguous multi-face reference crops; retire ordinary face tracks through empty frames; renew bounded observation windows without reviving stale access evidence. Preserve unknown review images even when liveness is inconclusive.
- Reject stale native input after scheduling or reader/backend changes. Share detection only for the exact same frame and engine generation. Bound stalled/partial FFmpeg reads and scope decoder cooldown to the failed source.
- Pair stream wall and monotonic clocks before event initialization, so fast recognition cannot be assigned a future timestamp and disappear from a guided test's results.
- Add mandatory genuine SCRFD/ArcFace parity checks to the packaged add-on CI job, with verified model hashes and runtime model/OpenVINO diagnostics. Local CPU/GPU parity is a computation check, not a field accuracy or speed benchmark.
- Add optional Telegram and WhatsApp registration with a Hebrew form, contact details, validated face photos, guest validity and explicit final confirmation. Reuse the existing identity stores, with private registrar allowlists, signed WhatsApp callbacks, durable duplicate handling and masked credentials.
- Apply FaceID interface permissions to verified existing Home Assistant accounts, with explicit administrator-enabled enforcement, restricted viewer/operator screens and temporary guest grants tied to guest validity and revocation. A face registration does not create an HA login.
- Store Access1 entry-permission requests separately as pending. Actual external user/grant provisioning is deferred by agreement; no new door permission is claimed or applied by the bot.
- Preserve existing gallery, configuration, recognition thresholds and Home Assistant add-on update path. This is a testing release: recognition latency, resource use and end-to-end Access1 behavior on the user's NUC still require field acceptance.

## 6.10.5 — 2026-12-08 (testing)

- Keep rejected reference crops retryable within the original 30-second observation window; four early bad crops no longer permanently discard an active event. Back off after repeated rejections and preserve all event, identity, liveness and access guards.
- Skip repeated inference for an unchanged rejected reference crop and separate transport retries from image-quality retries.
- Request original-resolution Frigate reference crops explicitly instead of inheriting snapshot resizing.
- Capture exact size, detection-score and quality-score rejection counts, effective thresholds and input dimensions without exporting images or identities.
- Correct the diagnostic page's stale claim that Access1 is disabled. Manual diagnostics still never authorize access.
- Field validation required: existing captures show association failures, not a proven gallery or Access1 failure. No identity thresholds have been lowered.

## 6.10.4 — 2026-12-08
- Automatic recognition can use a native Intel OpenVINO GPU when the installed ONNX Runtime exposes only CPU. FaceID compiles and warms both recognition models on the selected device before activating it. CPU fallbacks remain available.
- Automatic CPU tuning derives its thread setting from the process affinity and visible container quotas. Recognition and liveness use the same setting. Explicit backend, thread, spinning and camera decoder choices retain their meaning.
- VAAPI video decoding independently selects an accessible Intel render node, including on systems with more than one GPU. A decoder reports GPU activity after it delivers a frame.
- System Health reports the requested and active backend, visible OpenVINO devices, effective CPU budget, configured inference threads and the reason for a fallback.

## 6.10.3 — 2026-12-08
- Frigate remains the default event source. Setup adds opt-in native face detection, shadow comparison, direct RTSP cameras, restream selection and geometry diagnostics.
- Up to two cameras can reserve a native or shadow watcher. A camera-wide pause after recognition is configurable per camera and defaults to zero, allowing the next arrival to wake recognition immediately.
- Keep-open is optional. Native recognition reuses its watcher reader. Resources includes native and Frigate decoders, including both readers when a shadow camera is also processing a Frigate event.
- Strict stream timing remains the upgrade default. Settings can select drift following for comparison. A stream reads the selection at reconnect. Strict timing can reject fresh frames when clocks drift, while drift following can accept delayed frames when decoding falls behind.
- Include FaceID-only cameras in the Access1 directory and count failed native hardware decodes toward the existing CPU fallback.
- Under the gallery cap, trim an isolated reference, protect the newly added photo and preserve its source on restore. Sample recording frames sequentially at the same selected positions.

## 6.9.5 — 2026-11-22
- Integrate native OpenVINO inference, VAAPI decoding, anchor refresh, setup wizard and site settings transfer from the 6.9.4 handoff.
- Reject gradual video backlog even when decoder reads block. Stream clock drift can trigger a reconnect instead of accepting increasingly old frames.
- Bound pending audit writes to 200 and drain older writes before final evidence, including after the warning timeout.
- Upgrade through the existing Home Assistant add-on repository. Installed options and persistent data are retained.
- Hardware acceleration and connected-door behavior require validation on the target installation.

# 6.9.4 Claude test build

Same as 6.9.3 with one change reverted at the user's request:

- FaceID Settings page: back to the 6.9.2 layout, with one "שמירת כל השינויים" (Save all changes) button in the page header. The per-section "שמירת הסעיף" buttons from 6.9.3 are removed.
- Everything else in 6.9.3 is kept: step 3 flash fix, walk-test banner, site file export/import, grouped Home Assistant options page, no rig default for the Frigate address. Recognition, association, liveness, thresholds and Access1 requests are unchanged.

# 6.9.3 Claude test build

Last planned wizard release. Recognition, association, liveness, thresholds and Access1 requests are unchanged.

- Step 3 picture: with face measurement on, each measured picture is fully prepared before it replaces the visible one (plain pictures already were), and a failed measurement keeps the last picture instead of jumping back. This removes the flashing seen on the rig. The Cameras page uses the same picture and gets the same fix.
- Step 3 now says: measurement only, the door still opens on a normal recognition; the walk test is in step 6.
- While a walk test runs, every wizard step shows a banner: camera, time left, "the door will not open", and a Stop button.
- Site file (step 6): export downloads one file with FaceID settings and each camera's profile and stream decode. It holds no passwords, no Frigate/MQTT connection, no RTSP addresses, no internal key and no people (the gallery has its own backup). Import shows what would change and applies only after confirmation, through the same safe apply and one-step undo as the rest of setup. Cameras that do not exist in Frigate are skipped and listed; a direct-RTSP camera keeps its current source if this site has no RTSP address for it. A new camera, or one whose picture source changed, needs its view approved in step 3. Importing the file on the site it came from changes nothing.
- Home Assistant options page: options are grouped (Connection, Engine and stream, Recognition, Liveness, Access1, Backup and retention, Gallery and review, Clips, Site and tracking, Automations) in that order, with group names. A new installation shows only ten options; the rest stay accepted and keep any value already saved. Home Assistant draws this page and gives it a single Save button; per-section saving is on FaceID's own Settings page.
- The Frigate address no longer defaults to the test rig: a new installation starts in setup mode and opens the wizard at Connect.
- FaceID Settings page: each section (Defaults, Backup, expert thresholds) has its own Save button, enabled only when that section changed, and saves only its own fields. The single "save all" button is gone.

# 6.9.2 Claude test build

Setup screen fixes from the 6.9.1 rig test. Nothing else changed.

- Check the view: the picture is the same live view as the Cameras page. It keeps retrying while the camera stream starts (6.9.1 showed a black frame when the first picture was not ready yet), refreshes continuously, and has "measure faces": each face's size against the camera's minimum, without any access request.
- Enroll and Access1: the existing People and Access1 screens now open inside the wizard step, with Back/Next kept, instead of leaving the wizard. The wizard also remembers its step if you leave it.

# 6.9.1 Claude test build

Guided setup in FaceID, plus the camera fix from the 6.9.0 rig test. Recognition, association, liveness, thresholds and Access1 requests are unchanged.

- Setup screen (Management → Setup), six steps: Connect, Choose cameras, Check the view, Enroll, Access1 (optional), Review and test. A blank installation opens it automatically; an upgrade keeps its dashboard. Enrollment and Access1 pairing use the existing screens.
- Check the view: live picture, stream probe with a recommended decode (saved only when confirmed, or keep the general settings), manual values when the stream cannot be probed, and "picture is right: approve camera".
- Walk test: for up to 2 minutes on a chosen camera, recognitions are shown with liveness and time to recognition, and no Access1 request is sent. The door does not open.
- Review: connections, engine, gallery, each enabled camera's decode and box matching state, Access1 state; finish setup; undo the last setup change.
- Cameras on upgrade (6.9.0 rig finding): every Frigate camera, on or off, is accepted at the first check after an upgrade, so a camera turned on later behaves exactly as before. An installation already on 6.9.0 accepts the cameras it skipped. Only cameras in use have their stream probed.
- All cameras are watched: one read of Frigate's configuration every 10 minutes covers cameras that are off too, so a change made while a camera is off is caught before it is turned on. A camera added to Frigate after the upgrade needs its view approved before box matching.

# 6.9.0 Claude test build

Backend for the setup wizard (the guided screens follow in 6.9.1). On an upgrade nothing changes: the 6.8.7 settings stay where they are and are used exactly as before.

- Setup state: `setup.json` records whether this is an upgraded or a blank installation, the setup schema version and each camera's validated geometry. An upgrade is recorded as `migrated` and keeps working as before; a blank installation is `fresh`.
- Blank installation: without an MQTT broker (or Frigate address) FaceID now starts in setup mode instead of stopping, with the UI available through Home Assistant. Recognition and Access1 start once both connections are set.
- Frigate discovery reads camera names, restreams, detect size and the MQTT topic prefix from Frigate's configuration. FaceID then probes the exact restream it decodes (local FFprobe, one at a time, 10 s limit) for codec, size and frame rate. Frigate's admin-only probe endpoint is not used. If Frigate cannot be read, setup offers manual values.
- Recommendations, never silent changes: decode width (native, or 1920 px above that), frame step (about 8 fps) and GPU decode are recommended from the probed stream and saved per camera only when confirmed. A camera without its own values uses the add-on options (the 6.8.7 behaviour).
- Geometry guard: each used camera's source, restream, detect size, stream size and a keyed digest of its inputs are compared with what was validated. If one changes, Frigate box association is paused for that camera (a stored-face match is still accepted), the log and `/api/health` say what changed, and it resumes after the view is checked again or the change is undone. An upgraded installation accepts the geometry it finds on its first check.
- One copy of each setting: tuning stays in `settings.json`, camera settings in `camera_profiles.json`. A Frigate/MQTT connection entered in setup goes to `connection.json` (private, not part of the downloadable backup, never returned by the UI) and takes precedence over the add-on options.
- Apply and rollback: setup changes to these files are written as one operation with a backup and a journal. An interrupted apply is undone at the next start; the last apply can be rolled back in one step.
- Setup endpoints (`/api/setup/...`) require the verified Home Assistant administrator through the sidebar, like Access1 pairing.
- Startup logs `effective configuration: {...}` (no secrets) for before/after comparison.
- Recognition, thresholds, liveness, enrollment, Access1 requests and the 6.8.7 timings are unchanged.

# 6.8.7 Claude test build

Capture 30 (6.8.6): with the recognition thread held off, writing the Access1 attempt row still took 486 ms of the 530 ms before the POST; recognition to `ha_command_accepted` was 1.11 s. The row was committed with a full disk flush (synchronous=FULL).

- The Access1 attempt row is written in its own immediate transaction with `synchronous=NORMAL` (WAL): atomic and kept across a FaceID crash or restart, without waiting for a disk flush. Only a power cut at that instant could lose the row; requests are never replayed. All other audit writes keep full sync.
- The write is timed in two parts: `access1_attempt_lock` (waiting for the database write lock) and `access1_attempt_commit` (insert and commit); `access1_attempt_insert` stays the total.
- Duplicate refusal, request content, checks, thresholds, association, liveness and enrollment unchanged.

# 6.8.6 Claude test build

Capture 29 (6.8.5): the drift fix holds (836 ms followed over 82 s, no rejections; a warm reader was ready 334 ms after the trigger). Access1 was queued 7-16 ms after recognition, but the POST started 101 ms and 376 ms after queueing, so recognition to `ha_command_accepted` stayed at 616-850 ms. Before the POST the connector writes its `access1_attempts` row to the same SQLite database (WAL, synchronous=FULL) that the recognition thread was writing the audit flush, evidence and observation to at that moment.

- The recognition thread holds its post-recognition bookkeeping (audit flush, evidence image, notification, observation) until the Access1 POST has started, at most 0.5 s. The connector releases the hold right before the POST, or when the request ends without one (blocked, duplicate, failure).
- The time before the POST is measured in parts: `access1_pre_insert` (evidence and identity checks), `access1_attempt_insert` (the database row) and `access1_pre_post` (all of it), in the capture and in the timing log.
- The first Access1 result check runs 0.1 s after a pending POST, then 0.2 s, then every 0.3 s as before. This only makes `accepted` appear sooner in FaceID; the door does not wait on it.
- Request content, checks, thresholds, association, liveness and enrollment unchanged.

# 6.8.5 Claude test build

Captures 27 and 28 (6.8.4 diagnostics): the warm reader's measured lag rose ~12.5 ms per second while every read waited one frame interval (~120 ms) and none returned at once. The decoder keeps up; the stream's timestamps run ~1.2% slow against the N100 clock. After ~60 s this drift crossed the 750 ms limit and fresh frames were rejected (`buffering_growth`), which would also force needless reconnects on a longer hold.

- Stream freshness follows clock drift: while every read in the last 10 s blocked for its frame, the lag is measured against the earliest offset of that window instead of the whole connection. Any read that returns at once (frames were queued) keeps the strict baseline, so a real decoder backlog is still rejected at 750 ms. `drift_ms` (drift followed so far) is in the reader report and capture samples.
- Access1 is queued as soon as recognition completes, before the audit flush, evidence image, notification and log line (these took ~0.13-0.17 s before the request). The request content and its checks are unchanged.
- Thresholds, association, liveness and enrollment unchanged.

# 6.8.4 Claude test build

Diagnostics only; recognition, association, thresholds and Access1 behaviour are unchanged. Captures 24 (native width) and 25 (1920) both show the warm reader's lag behind the stream clock growing while idle until frames are rejected (`buffering_growth`) about 40 s after the last event, but the log could not show whether, why or how often the reader reopened, and capture CPU covered only the Python process.

- Every stream reopen is logged: `Stream reader reopening: reason=... after N s, lag_ms=... read_wait_ms=... instant_reads=...% generation=... retry_in=...`, then `Stream reader reopened: first usable frame after N ms (generation N)`. Reasons: `catch_up_timeout`, `read_failed`, `stream_closed`, `open_failed`, `frame_too_large`, `decoder_error`.
- `buffering_growth` rejections log the lag and read wait. Read wait shows the cause: reads returning at once (high `instant_reads`) while the lag grows mean a real decoder backlog; reads blocking about one frame interval (about 120 ms) mean the decoder keeps up and the stream clock itself drifts.
- Recognition capture: each one-second resource sample has `container_cpu_percent_one_core` (whole add-on container, FFmpeg included) and `reader` (state, generation, reopens, lag, read wait, instant reads). Reader starts and reopens are run-level records (`reader_started`, `reader_reopen`, `reader_reopened`), also between events.

# 6.8.3 Claude test build

Review of capture 21 (6.8.2: recognized 2.75 s, Access1 `ha_command_accepted` 3.69 s, all three samples associated by Frigate's box): a face once bound by the box was accepted on later frames by its tracker ID without re-checking that the box was fresh, so `association_box` records did not prove a fresh check per sample. One person could replace another in the same spot.

- Every sample associated by the box rule now needs its own fresh Frigate box (frame time within 2 s, face centre inside); a bound tracker ID no longer counts. Otherwise only an anchor match associates.
- A frame that arrived before the event started (possible with a warm reader) is never evidence for that event (`stream_frame_rejected`, reason `frame_before_event`).
- `association_box` records include `box_age_ms`.
- Thresholds, enrollment and Access1 result polling unchanged.

# 6.8.2 Claude test build

Log on 6.8.1: every new GPU reader delivered one frame and stalled (`GPU stream stalled after 1 frames; reconnecting`). The reader reads exactly one frame per FFmpeg showinfo report, but FFmpeg's default output timing for raw video may duplicate frames when the restream's timestamps jump at connect; an unreported 15 MB frame then blocks the pipe while the reader waits for a report. The camera preview uses the same reader, so it showed a frame about every 3 s.

- GPU reader: `-vsync passthrough` (exactly one output frame per filtered frame) and frame thinning by count (`framestep=3`, about 8 fps from 25 fps) instead of the timestamp-based fps filter.
- Camera preview decodes each fetched frame before swapping it in.
- Access1 connector enabled again (test rig with reader and relay disconnected), so access events are produced end to end. With the connector active, the live-access snapshot path and live-work priority are active as in production.

# 6.8.1 Claude test build

Field capture on 6.8.0: GPU decoding ran, but the first two GPU readers of a walk-up stalled after a few frames (each needed 3 s to notice), leaving the stream unusable for about 9 s; a later reader ran without interruption. The second walk-up, on an already open reader, was recognized in 2.8 s with samples 0.34 s apart. Far faces at 1920 px width (65-88 px) identified at 0.39-0.48, below the 0.50 threshold. The warm hold was still 0 s in the saved options.

- GPU reader: the frame-rate limit now runs after frames leave the GPU, the decoder gets 8 extra surfaces, FFmpeg progress output is off, and a stall is detected after 1.5 s. A stall is logged as `GPU stream stalled after N frames; reconnecting`; `GPU (VAAPI) decode active` is logged at the first frame.
- `stream_decode_width` defaults to 0 (native size). A saved value is kept; set 0 in the options.
- Anchor tilt limit raised from 0.17 to 0.26: this camera looks down and frontal walk-ups measure 0.08-0.25, so sharp frontal anchors were being refreshed needlessly.

# 6.8.0 Claude test build

Field capture and log on 6.7.9: the startup line showed `warm hold 0 s` (the saved option was 0); per-sample audit writes held the recognition worker for about 80 ms and once 0.9 s; samples were 0.5-0.8 s apart; the camera preview blinked every frame and the frame route often answered `503 stream_starting_or_no_valid_frame` because CPU decoding of the 5 MP H.265 stream falls behind and reconnects.

- GPU stream decoding (`stream_gpu_decode`, default on): stream readers decode with the system FFmpeg on the Intel GPU (VAAPI), scale on the GPU to `stream_decode_width` (default 1920, same aspect; 0 keeps the native size) at 10 fps, and take each frame's media time from FFmpeg `showinfo`, so the reader's freshness and backlog rules are unchanged. The image adds the Intel media VA driver. Three consecutive GPU sources without a frame switch the reader to CPU decoding for 10 minutes; the log reports which decoder is active.
- Per-sample audit rows, liveness state and pending review images are written by a background writer in submission order, with observation rows stamped at sample time. The queue is drained before a recognized or ignored decision writes its final evidence.
- A stream step that processed a frame starts the next one immediately while the event still needs evidence, instead of waiting for the 0.25 s tick.
- Camera preview: each frame is fetched once into memory and shown from there (the frame route is no-store, so reusing its URL downloaded it twice and blanked the picture). The "no image" notice needs three failures and no frame for 5 s.

# 6.7.9 Claude test build

Field capture on 6.7.8 (three walk-ups from the far side of the entrance): recognition took 5.1, 13.5 and 7.1 s. The face tracker keys a face to its first sighting; a face walking from far and angled (about 90 px) to near and frontal (150-180 px) no longer resembled it, so every frame started a new track and reset liveness and samples (`face_track_changed`).

- A lone face inside the lone event's fresh Frigate box keeps its evidence when the tracker re-keys it (`face_track_rebound`). Identity and liveness must still agree on every sample; two faces or two person events reset exactly as before.
- Warm reader diagnostics: startup log `Stream readers: warm hold N s after an event, M decoder threads`; captures report `warm_readers` and `warm_seconds`. A reader released while a camera preview is open now also stays warm.
- Recognition capture keeps evidence resets, rejected samples and re-binds when the record cap is reached.

# 6.7.8 Claude test build

Field capture on 6.7.7: Frigate announced the event before storing it, the first anchor fetch got `metadata_not_ready`, and the fixed 2 s retry left a detected face waiting about 1.5 s for its anchor.

- Anchor fetches that Frigate has not stored yet retry every 0.3 s (up to 8 fetches) instead of once after 2 s.
- Box association no longer waits for the anchor: a lone person event with one detected face inside Frigate's fresh person box starts collecting evidence at once. The anchor still loads and is compared as before when it arrives. Two people, two faces or a stale box wait for the anchor exactly as in 6.7.7.
- Camera preview: frames are preloaded off-screen and swapped only when complete; one failed frame keeps the last picture, and the "no image" notice appears only after three failures in a row. The frame no longer resizes on every refresh.

# 6.7.7 Claude test build

Field capture on 6.7.6: Frigate returned the same blurred, side-turned best snapshot on every refresh, so a sharp frontal face scored 0.19-0.29 against it for 19 s and was never associated. The idle warm reader drifted past the 750 ms backlog limit after about 50 s.

- Frigate box association (`frigate_box_association`, default on): when this is the only person event on the camera and the frame has exactly one detected face, the face whose centre lies inside Frigate's current person box for the event (detect coordinates scaled to the stream, box frame time within 2 s, 15% margin) is associated even if the anchor does not match. The same tracked face then stays bound while it is the only face. Two people, two faces, a stale box or unknown detect resolution fall back to the anchor comparison unchanged. Identity, liveness and the three-sample rule are unchanged.
- Anchor refresh skips the model when Frigate returns the identical crop, and such a fetch does not use up the 3-refresh budget.
- Stream reader decodes with 2 FFmpeg threads (`stream_decode_threads`, 1-4) so a full-resolution stream no longer falls steadily behind.
- `stream_warm_seconds` now defaults to 0 (off). An existing saved value is kept; set it to 0 in the app options.

# 6.7.6 Claude test build

Built on 6.7.5. Native OpenVINO stays opt-in; Access1 stays disabled in this test build.

- Anchor refresh: an event anchor that is blurred, turned down (for example to a phone) or repeatedly fails to match the stream face is replaced by a newer Frigate crop before any association. At most 3 refreshes per event, 0.75 s apart. An anchor is never swapped after association, and a replacement resets evidence. A crop without exactly one usable face is retried up to 4 times instead of ending the event after 2.
- Face quality now records up/down head tilt (`pitch`) from the five landmarks. It grades the anchor only; stream-frame gates and all thresholds are unchanged.
- Warm stream reader: after an event the observation reader stays connected for `stream_warm_seconds` (default 60, 0 disables, at most one idle reader), so the next approach skips the RTSP connect and keyframe wait.
- OpenVINO: the recognizer is compiled for a fixed batch of 1 (as benchmarked), OpenVINO CPU honours `cpu_threads`, and startup warmup runs 3 passes.
- Recognition capture: repeated `snapshot_skipped` records fold into one counted record, lifecycle records (trigger, anchor, stream ready, samples, result) are kept when the record cap is reached, and anchor comparisons record the face box, size, detector score, tilt and sharpness.

# 6.7.5 OpenVINO commissioning build

Added opt-in native GPU and CPU inference, explicit fallback with active-evidence invalidation, and backend-aware recognition timing capture. Access1 submissions are disabled in this commissioning package.

# FaceID 6.7.4

Operational build. Restores automatic recognition and Access1, restores full recognition capture and retains the timestamp comparison. See the short test guide for a live output check.

## Previous builds

## 6.7.3-timestamp1

Temporary isolated diagnostic. Compare both OpenCV timestamps on the same frame, with baseline and local model load, plus sequential native FFmpeg and RTP references. Production timestamp and access decision code are unchanged.

## 6.7.2 — 2026-11-09
- Merge the stream3-derived 6.7.1 calibration/UI and Access1 result-ordering fixes into 6.6.16-access1.early1.
- Camera calibration and preview follow the configured source, reuse bounded shared readers and never submit access.
- Keep live subject association, three-sample liveness safeguards, early anchor work, scheduler/resource limits and full capture diagnostics.
- Bound calibration admission; yield to live recognition and expire unused preview leases. No source fallback.
- Align all release labels, Ingress and rebuilt assets. Keep installed gallery, mappings, pairing and CPU/security settings.
- Offline regression and image verification are documented separately. Real-camera latency and final Access1 acceptance remain rig-validation gates.

# FaceID 6.6.16-access1.early1

Detect fresh live face candidates during the event anchor fetch, retry and reference-face processing. Only a current, uniquely associated candidate can enter normal liveness confirmation.

[English guide](docs/INSTALL-TEST-EN.txt) | [עברית](docs/INSTALL-TEST-HE.txt)

# FaceID 6.6.15-access1.anchor1

Retry temporary anchor failures within the existing event deadline and report MQTT subscription acknowledgement and selected-camera event delivery in the passive capture.

[English test guide](INSTALL-TEST-EN.txt) · [מדריך בדיקה](INSTALL-TEST-HE.txt)

# 6.6.14-access1.capture1 — 2026-11-06

Add an opt-in, bounded full recognition capture to the retained diagnostic page.
Record safe camera readback and actual dispatch, presession rejection reasons,
snapshot/restream/direct normal-path timings, subject association and PAD/sample
progress, process resource use, and existing Access1 submission/result handling.
Private input previews expire and are excluded from the exported report.

Preserve ordinary recognition, liveness/association thresholds, source trust,
Access1 policies and all prior manual diagnostic modes. Recorder failures are
isolated. No production optimization or field performance claim in this pass.
See the short EN/HE test guides and developer handoff.

# 6.6.13-access1.resource1 — 2026-11-06

Bound idle historical indexing and cache successful no-face results. Stop unused
snapshot/JPEG demand. Validate structured frames on demand and reject duplicates
before inference. Preserve freshness at processing start and evidence expiry.

Bound stream anchor fetches to two workers; preserve active tracking when a second
event arrives. Share conservative event-subject association with secure snapshots.
Gate operational previews on a short administrator viewer lease. Add resource and
timing diagnostics. No model/provider/default CPU/Access1 backend changes.

Ready for rig validation; see the included EN/HE guide and test results. Three
distinct liveness/identity samples and stricter saved requirements are preserved.

## 6.6.11-access1.test1 — 2026-10-30
- Restore operational startup according to saved settings (no forced setting changes).
- Allow isolated administrator diagnostics alongside live recognition; never pause cameras.
- Reject invalid PTS and stale decoded samples before expensive diagnostic inference.
- Remove redundant diagnostic post-processing sleep; retain minimum cadence.
- Export actual backend version rather than a cached page's release label.
- Keep preview/startup/crop/direct-RTSP/CPU benchmarks and all access safeguards.
- No RTSP evidence is promoted into production authorization; no liveness reduction.

# 6.6.10-access1.diag5 — Startup preview observation

- Inspect successive frames for12 seconds instead of accepting the first buffer.
- Four-image private startup sequence; explicit low-detail/inconclusive warnings.
- Image detail and timestamp issues reported separately; neither grants admission.
- Preserve existing recognition, liveness, Access1 and diagnostic-only isolation.

# 6.6.9-access1.diag4 — private preview, crop comparison and bounded benchmarks

- Diagnostic-only runtime retained; no recognition workers or Access1 startup.
- Private owner-scoped previews of camera and detector inputs; RAM-only expiry.
- Same-frame pre-detection crop comparison; map face coordinates back to original
  image before unchanged quality, liveness and identity checks. Preserve ambiguity.
- Separate empty-frame search budget from 24 single-face sample budget; stop reasons.
- Sequential temporary 2/4-thread CPU sessions with wall/CPU/memory/run limits and
  numerical equivalence check. Installed settings and model sessions unchanged.
- Preserve direct RTSP packet testing; refresh bilingual guide and stale UI copy.

## 6.6.8-access1.diag3 — 2026-10-30

- Diagnostic-only startup: automatic recognition and Access1 remain stopped; saved configuration unchanged.
- Add latest-frame restream decoding, three-trial quality/liveness/identity timing and explicit rejection reasons.
- Reuse installed models and policy helpers; retain all packet/direct RTSP diagnostics.
- No production admission from diagnostic frames. Includes bilingual testing and rollback guide.

## 6.6.7-access1.diag2 — 2026-10-30

- Add bounded 30-second Frigate restream clock/buffering diagnostic.
- Fix signed RTP timestamp calculation; separate SSRC changes, wrap-compatible progression, backwards changes and sequence anomalies.
- Add relative buffering and sender clock evidence, compound RTCP feedback and camera-labelled reports.
- Preserve Direct RTSP and Compare both. No production recognition, liveness or Access1 changes.

## 6.6.6-access1.diag1 — 2026-10-30

- Add administrator-only packet-timing comparison of Frigate restream and direct RTSP.
- Sequential, bounded, low-priority diagnostics; ephemeral credentials and redacted reports.
- Add Settings link and English/Hebrew test guide.
- No recognition, liveness, Access1 authorization, defaults or data migration changes.

## 6.6.5-access1.1

FaceID 6.6.5-access1.1 — focused embedding/scheduler maintenance release
Local fork based on 6.6.4-access1.1 / upstream 6.6.2. 2026-10-30.

Changes
- One CPU recognition-model warmup inference runs before camera workers start.
  It uses a synthetic zero image through the installed model's get_feat()
  preprocessing. It is not an event or a face, and never updates identity,
  gallery, liveness, confirmations, notifications or Access1. Startup takes the
  warmup time instead of the first visitor paying that cold-inference cost.
  Accelerated providers are left unchanged. A failed warmup logs a categorical
  warning; real inference still has to succeed normally.
- embed_face now rechecks the existing embedding after acquiring its lock.
  Two concurrent callers sharing the same face object do not calculate it twice.
  No embeddings are shared across different face objects/events/frames.
- Event-correlated embedding_scheduler_wait and embedding_compute timings split
  the existing face_embedding duration. Compute still calls the same installed
  model.get(), so it includes alignment, preprocessing and model execution.
  No replacement alignment or recognition implementation was introduced.
- Bounded per-engine timing counters report p50/p95 wait and compute time,
  failure count and startup warmup status through the existing health report.
- Secure-live sampling no longer repeatedly enqueues work whose snapshot
  timestamp is missing, stale, future, before the event, or already consumed.
  These jobs previously reached the same execution gate and returned without
  useful image work. Execution-time gates remain intact to handle races.
  Fresh valid timestamps resume sampling; notification-only sampling is unchanged.

Preserved
Model weights, FP32 precision, library versions, face alignment, gallery math,
similarity thresholds, liveness model and required frame count, same-identity
and duplicate-evidence guards, source provenance, expiry, TLS/security settings,
Access1 mappings/permissions/APB/interlocks/timetables, POST deduplication and
the prior separate receipt worker. No motion analysis or live door operations.
No automatic CPU setting change: saved cpu_threads=2 remains 2 after upgrading.

Measured evidence and limits
Your successful event: 8.04 s MQTT-to-recognition; about 4.87 s inside embedding
across three frames; about 51 ms liveness; 565 ms Access1 result round trip.
Your startup log confirms CPUExecutionProvider, cpu_threads=2, spinning=true.
Local synthetic-input FP32 benchmark: two threads median 208.65 ms versus four
100.36 ms. Eight local CPUs were visible in that initial benchmark.
Separate old/new path comparison under a four-CPU Docker quota: at two threads,
first embedding 336.67 -> 157.91 ms; at four threads 105.31 -> 108.35 ms (no cold
benefit demonstrated there). Warm medians at four threads were about 98 ms.
Outputs were bit-identical for the tested synthetic inputs. These small local
benchmarks do not measure biometric accuracy or guarantee your HA latency.
The benchmark used the public Immich buffalo_l recognition artifact, hash
4c06341c33c2ca1f86781dab0e829f88ad5b64be9fba56e56bc9ebdefc619e43;
your installed file's hash was not collected. No downloaded model is packaged
or substituted for your existing model. See benchmark logs and deployment guide.

## 6.6.4-access1.1

FaceID 6.6.4-access1.1 — local focused speed and timing release
Base: local 6.6.3-access1.1, derived from upstream 6.6.2. 2026-10-30.

Implemented
1. The existing ordered identity worker still validates and POSTs each event
   once. Pending/uncertain receipts move to a separate bounded GET-only worker.
   A slow receipt no longer holds the submission queue. Direct synchronous
   present() callers keep their previous behaviour unless defer=True is explicit.
2. Receipt tracking retains the original evidence expiry and eight-second
   reconciliation window, with an additional monotonic deadline against clock
   rollback. No GET starts after the deadline; an in-flight HTTP call retains
   its existing transport timeout. Each job is pinned to its original transport;
   disconnect/re-pair stops reconciliation rather than redirecting it.
3. A full result queue, expired evidence or failed tracking stays unconfirmed.
   There is never a retry POST or a local access grant. A late pending display
   cannot overwrite an already terminal receipt for the same request.
4. Liveness loads its ONNX runtime before MQTT processing starts, moving model
   loading out of the first real person's observation. Failure remains blocking
   in required mode. No synthetic frame counts as liveness proof.
5. CPU-only liveness now honors the existing explicit cpu_threads and
   cpu_allow_spinning settings. Defaults and accelerated providers are unchanged.
   No new forced thread count; fewer threads are not automatically faster.
6. Optional timing_diagnostics (default false) logs event-correlated stage times.
   Existing bounded performance metrics also include the new measured stages.
   Waiting for an unchanged capture timestamp or duplicate image is explicitly
   reported, rate-limited to one note per second per event while diagnostics is on.

Preserved
Three-frame liveness configuration and all other configured frame counts;
same-subject binding, duplicate evidence checks, model weights, thresholds,
face selection, freshness/expiry, source provenance, TLS, identity mapping,
deterministic request IDs, duplicate POST prevention, single ordered POST worker,
Access1 permissions/APB/interlocks/timetables, firmware, relay behaviour, UI flows.
No motion analysis. No live application, relay or door was operated in testing.

Limits
This does not change Frigate's rate of fresh event snapshots, remove no-face
history cards, or change false-person detections. Fast-mode scheduling stays
250 ms; frame/attempt limits remain unchanged. The Access1 server itself is not
edited: POST timing includes its processing and network round trip and is NOT
a direct measurement of its authorization algorithm. Final result tracking is
separate from physical door-contact confirmation. A faster UI result is not
proof of a faster physical opening.

Offline evidence
With a fake receiver imposing an 800 ms receipt delay, the second POST started
at 1382.91 ms in the baseline and 141.52 ms in this build (local host timings,
including test database/filesystem overhead). This proves queue isolation, not
end-to-end HA performance. Local synthetic-input PAD warm median was 6.98 ms
with defaults and 11.60 ms with 2 threads/no spinning. Accordingly no default
CPU tuning is imposed. Model-load time moved to startup, not eliminated.
See benchmark.log for exact measurements and regression.log for final checks.

# 6.6.3-access1.1 — Access1 results and liveness safeguards

FaceID 6.6.3-access1.1 — focused local maintenance release
Base: supplied upstream FaceID 6.6.2. Date: 2026-10-30.

Changes
- Accept Access1 native relay_activated, blocked and expired_unconfirmed receipts.
- Keep execution confirmation separate from physical door-open confirmation.
- Retain safe backend reason codes and categorical transport/result errors.
- An uncertain POST is still never replayed: existing bounded GET reconciliation
  and deterministic request identity/deduplication remain unchanged.
- Reject non-finite or wrong-shaped liveness model output as unavailable.
- Bind secure-live liveness evidence to a sufficiently matched identity; reset
  accumulated proof and identity votes on a subject change. Duplicate embeddings
  cannot add live proof. Continue binding individually live samples during
  recovery from an earlier failed sample. Ordinary and continuous monitoring
  paths are unchanged. This does not add hardware depth/IR or certify spoof resistance.
- Normal individually-live warmup is INFO; failed samples remain WARNING.
- Explicit minimal add-on .dockerignore prevents inherited exclude-all rules
  from hiding the deployment source. Version labels identify this local fork.

Unchanged
Model weights, score thresholds, required live-frame count, camera acquisition,
freshness, TLS, queue bounds, Access1 authorization, timetables, APB, interlocks,
relay pulse settings, gallery and pairing schemas. No firmware/integration/mobile
update is needed. No live doors were operated during preparation.

Known/deferred audit items
Advisory mode is not a substitute for required liveness on an access camera.
Continuous monitoring still needs the separate secure Frigate access path and
its existing fast_recognition/full-image settings. UI readiness, attempt-budget
validation, intercom diagnostic frame-source/deduplication, global boolean option
encoding and the second-factor UI scope are not changed in this focused pass.
Keep the currently working required-liveness camera configuration.
Capture speed is not changed; no performance improvement is claimed.


# Changelog

## 6.6.2 — Persistent camera frames and immediate recognition popups

- Native full-image recognition reuses a persistent Frigate RTSP connection instead of opening a multi-second snapshot for every check. Presence-mode connections stay warm while inference still follows person occupancy.
- Readers retain only the newest frame, monitor stream timestamps for decoder backlog, reconnect on stalled sources, and use bounded authenticated capture when RTSP is unavailable. Diagnostics show connection state and received-frame age.
- Each new recognition immediately replaces the current test popup and restarts its five-second timer, without a waiting queue during busy periods. The history includes all recognition alerts when this mode is enabled.
- Existing event recognition, identity confirmation thresholds and access-control evidence remain unchanged.

## 6.6.1

- Fix full-resolution native camera recognition: the existing full-image option now captures the configured Frigate main restream for presence/continuous modes instead of the low-resolution detect image. Event/access evidence keeps its original behavior.
- Use the same source in camera preview and face analysis. Show live sampling state, source, resolution, usable face count, rejection reasons and actual processing time.
- Main-stream capture is bounded to two requests with timeouts; unsupported or unavailable sources are reported explicitly. Requires Frigate main restream and authenticated snapshot support; actual cadence depends on capture/inference time.

## 6.6.0 — Selectable camera recognition modes

- Choose per camera: existing event recognition, continuous sampling while Frigate reports people, or always-on sampling without a person event. Existing installations keep event mode by default.
- Track multiple faces independently and notify on each newly confirmed appearance, including rapid re-entry. Continue sampling beyond the old event retry budget while avoiding per-frame duplicate alerts.
- Configure sampling and observed-absence intervals. Bound concurrent camera jobs, use current images, reconcile missed Frigate activity, and stop stale work when camera settings change.
- Preserve identity/quality/liveness thresholds and secure Access1 admission checks. Improve the matching face image after confirmation and play native sightings from the recorded camera/time window around recognition.
- Add migration, API/UI, tracking, repeated appearance, failure/reconnect, media, and security regression coverage. See docs/recognition-modes.md for setup and hardware verification limits.

## 6.5.8 — 2026-10-28

- Notification-only fast recognition samples bounded current camera frames instead of repeatedly recognizing Frigate's unchanged best event snapshot. Identity thresholds, consensus and verified Access1 capture rules remain enforced.
- Select review evidence using measured image quality and sharpness; save the best qualifying crop for the confirmed identity before publishing notifications, including presence updates.
- Add an optional five-second popup for each confirmed encounter in the open FaceID interface, showing the event face and camera with a bounded queue. Enable it from the notification bell. Existing critical/watchlist notifications retain their policy.
- Show notification delivery age separately from capture-to-recognition latency; popup timing is not a camera latency measurement. HOMEii Beyond is a separate frontend and does not automatically inherit this popup setting.

## 6.5.7 — 2026-10-27

- Recover transient recording and network failures before advancing an event playlist; leave codec and permission errors visible instead of skipping every clip.
- Start event playback muted for mobile autoplay compatibility (sound remains available in the player), offer a play button when a WebView requires a tap, and stop active downloads when the player closes.
- Delay next-clip metadata until playback starts. Avoid loading observation history for every video byte-range request.
- If playback fails and Frigate ignores byte ranges, try the existing bounded shared clip cache once for seekable playback. Normal playback still streams immediately; only this compatibility fallback waits for preparation. Manual retry can return to the original stream.

## 6.5.6 — 2026-10-26

- Add a subtle translucent circular match score on event photos; distinguish similarity from recognition matching and omit missing scores.
- People with reference images show an active recognition status; image-quality advice is a separate hint and does not imply recognition is disabled.
- Dialogs have one bounded, keyboard-accessible scrolling body. Face timelines no longer trap scrolling inside a second viewport; scroll tracks remain hidden.
- Recognition decisions, thresholds, reference images and camera settings are unchanged.

## 6.5.5 — 2026-10-26

- Person playback opens on the latest event with video beside a chronological thumbnail list. Play selected event and play full sequence are distinct actions.
- Hide horizontal and vertical scroll tracks throughout the interface while preserving scrolling and keyboard navigation.
- Show face-search coverage and a direct action to complete historical search using retained local images and bounded Frigate snapshot batches. Background scans yield to live inference.
- Label the selected source as the search image, distinguish similar matches from confirmed person history, and refresh results after indexing.
- Keep recognition thresholds, identity decisions and access-control rules unchanged; expired or unavailable recordings cannot be reconstructed.

## 6.5.4 — 2026-10-26

- Home event filters stay behind a small icon: name/person, recognition status, watchlist and camera. Filters apply before pagination.
- Confirmed presence-only history now supplies the latest person location without inflating appearance counts.
- Similar-face search recovers the selected event from retained local evidence or original unknown-face vectors; empty historical indexes can be retried.
- Find similar faces in a vertical photo timeline, with additional events loaded without replacing earlier results.
- Recognition thresholds, identity decisions and access-control rules remain unchanged.

## 6.5.3 — 2026-10-26

- Put last-known locations at the top of the home screen, followed by a responsive newest-first recent-event grid; remove redundant explanatory copy.

- Show selected-face event details and video side by side on wide screens, with the larger column reserved for the clip.
- Group the photo, person name, camera, timestamp and optional similarity score beside the video; keep a compact stacked layout on mobile. Preserve playback and similar-face search.

## 6.5.2 — 2026-10-26

- Make person profiles event-first with a photo grid/list switch, newest-first timeline, compact identity summary and separate reference management tab. Preserve explicit reference enrollment.
- Show three person cards per row on wide screens with an optional list, compact status and secondary actions.
- Fall back to existing event snapshots when historical face crops are unavailable; retain bounded image retries.
- Collapse timeline filters and reference actions, normalize checkbox/radio sizing across forms, fix switch dimensions and semantics, and group camera controls without changing security policies.
- Improve responsive wrapping of settings, camera names and Home Assistant entity identifiers.

## 6.5.1 — 2026-10-26

- Publish confirmed identity immediately on non-retained `PREFIX/v1/recognitions`; HA recognition events and camera triggers use it without waiting for event end. Preserve the final enriched `v1/events` topic.
- Submit webhooks at confirmation, independently deduplicate accepted MQTT and webhook destinations, and briefly retry definite local rejection using the same payload. Never replay uncertain, expired or ended notifications.
- Move face-sample indexing and image persistence behind confirmed notification. Keep advisory body analysis and Frigate labels in final enrichment.
- Allow opted-in fast cameras to sample independently of Access1, prefer current event images at the configured resolution, and use bounded 250ms retries.
- Remove the ordinary 150ms visual debounce for alert subscribers and filter HA device triggers by their own camera.
- Speed up UI reads with three bulk person-statistics queries, bulk visit summaries, cached reference-image analysis invalidated on file changes, and lightweight cached-image existence checks.
- Prioritize visible home photos, decode images asynchronously, retry briefly unavailable evidence without a page reload, privately cache gallery JPEGs, and avoid refetching camera previews on unrelated renders.
- Add bounded MQTT-to-recognition and confirmation-to-publish metrics. Matching thresholds, distinct-frame confirmations, quality/liveness and Access1 admission requirements are unchanged.

## 6.5.0 — 2026-10-26

- Adopt a HOMEii/Linear-inspired workspace with graphite surfaces, restrained orange accents, thin borders and bundled Hebrew Heebo fonts; retain light/dark preferences.
- Replace the long sidebar with four task areas: activity, people, cameras and management. Preserve every existing route, direct link and advanced tool.
- Match the Analytics menu reference with outlined top navigation, colored circular topic icons and a two-column management directory.
- Group secondary header/person actions under a shared ellipsis menu with keyboard navigation and viewport-aware positioning. Keep one concise page information line and give photos/video more space.
- Add keyboard-accessible screen search (Ctrl/Cmd+K), focus containment/restoration and safe theme fallback when browser storage is unavailable.
- Simplify recent detections, person selection and last-location rails while retaining immediate video, chronological history and confirmed blacklist outlines.
- Clarify reference images versus assigned detections, make review actions easier to distinguish and label similarity as match level.
- Improve mobile controls, dense people/event layouts, modal presentation and reduced-motion support.
- Preserve recognition models, camera settings, access policies, API contracts and live-site configuration.

## 6.4.11 — 2026-10-26

- Integrate the consolidated 6.4.0-to-6.4.11 developer handoff while retaining the existing gallery, alerts, pairing and authorization boundaries.
- Honor explicit Frigate TLS verification settings and report actual Frigate/MQTT connection status.
- Add an HA-admin-only persistent Secure control (ON by default). OFF requires explicit risk acknowledgement and relaxes only Frigate certificate admission; HTTPS, authentication, identity, liveness, freshness and Access1 policy remain required.
- Synchronize Secure status with compatible Access1 and refresh connection status through read-only checks; no identity or door request is replayed.
- Acquire active event frames with original MQTT capture timestamps, reject stale/ended/duplicate evidence, and accumulate eligible identity observations during required liveness warmup.
- Prioritize live model work across detection, liveness and embedding; defer embedding until candidate eligibility. Add optional CPU-only thread/spinning tuning with existing defaults preserved.
- Improve review refresh, explicit reference selection, HTTP-ingress notification compatibility and bounded video readiness retries.
- Exclude temporary bench identity traces and per-frame profiling; retain operational failures, bounded health metrics and audit records.
- Block legacy recording-derived access evidence without changing ordinary recording recognition or enrollment.
- No camera settings, security choices or live installation data are changed by this release. Model weights, recognition thresholds and liveness confirmation requirements are unchanged.

## 6.4.0 — 2026-10-22

- Merge the Access1 identity connector and HA administrator pairing wizard without replacing FaceID 6.3.0 recognition, enrollment, alerts or video behavior.
- Manage identity-to-user and camera-to-reader mappings in Access1; publish a private HTTPS UUID/name directory without biometric media or permissions.
- Require fresh live evidence, confirmed liveness and actual authenticated verified Frigate HTTPS before presenting an identity; no relay/manual-open fallback or request replay.
- Retain camera UUIDs across temporary disable/re-enable and recheck camera enablement before submitting queued evidence.
- Preserve prior Access1 request history as historical records; document full backup, legacy mapping reconfiguration, revocation and certificate maintenance.
- Add scoped pairing credentials, administrator checks, TLS setup/validation, bounded result queries, safe localized diagnostics and wizard regression tests.
- Pin the websocket client dependency and validate the built HA add-on image offline in CI.

## 6.3.0 — 2026-10-21

- Upgrade InsightFace to 2.1 while retaining buffalo_l, 640px detection, recognition thresholds and liveness requirements; expose actual runtime providers and bounded inference timings.
- Separate live and clip workers, prioritize live inference, recover each job queue independently, and defer contended events without losing evidence. Identical snapshots do not count as new evidence; failed processing remains retryable.
- Add opt-in fast snapshot cadence per camera and realtime dashboard/appearance updates with polling fallback.
- Enroll a new or existing person directly from explicitly selected camera faces, with quality checks, deduplication, per-image results and retained rejected evidence.
- Select reference faces from already assigned history, including users with no reference photos.
- Open detection clips immediately, serve cached files or stream upstream with byte-range support, and preload only the next sequence clip metadata. Missing sequence clips are skipped with a visible count.
- Configure critical cameras, per-person recognition alerts and white/black lists. Confirmed blacklisted identities receive red detection/video outlines; list membership does not change Access1 access policy.
- Persist and deduplicate in-app recognition alerts. Discover an HA last-alert sensor; optional phone notification automation remains user-configured.

## 6.2.0 — 2026-10-18

- Simplified home with swipeable chronological activity and last-location people rails.
- Select a known person or unknown face to view cross-camera appearances, with explicit face selection for multi-face events.
- Person details play available clips in chronological sequence, skip unavailable clips, and allow jumping to individual locations. Older history is paginated in both the strip and the detail view.
- Direct add-person and unknown-face actions reuse the existing enrollment and face-search services.
- Last locations respect operator identity corrections; recently reviewed old events no longer displace newer occurrences.

## 6.1.1 — 2026-10-18

- **Fix Home Assistant app startup after 6.1.0:** the JSON camera-graph option is
  decoded to a real mapping before writing YAML. Version 6.1.0 encoded the JSON
  text as a string, causing `ScenarioManager` to fail with
  `AttributeError: 'str' object has no attribute 'items'` at startup.
- **Compatible recovery:** startup also accepts existing JSON-string camera graphs
  and validates their structure before passing them to scenario and appearance
  services. Existing camera links and gallery data are preserved.
- **Startup regression coverage:** executes the actual add-on encoder with jq,
  initializes both camera-graph consumers and runs the full application bootstrap
  with model loading, networking and HTTP serving replaced by test doubles.

## 6.1.0 — 2026-10-18

- **Photo search:** upload a photo to compare against the reference gallery and
  recorded face observations. Group photos require an explicit face choice.
  Search does not enroll anyone; adding the selected face is a separate action
  bound to its original server-side crop and embedding, with quality validation.
- **Cross-camera face timeline:** select a known person, an unknown review face,
  or a face in an event to see related events grouped by day and ordered by time.
  Camera/date filters, similarity thresholds, chronological direction, pagination
  and clip playback are available in the same workflow. Similarity remains a
  candidate signal; unconfirmed guesses never become identity history.
- **Historical coverage:** new usable face observations are indexed locally in
  the existing audit database, with at most eight distinct samples per event.
  A background scan recovers vectors from retained historical images and unknown
  metadata. Already deleted images cannot be recovered. Search crops obey the
  configured evidence age/count limits; vectors follow audit-history retention.
- **Everyday application UI:** added Gallery & Search, direct face-history actions
  from people and review screens, visible reference photos and simpler enrollment
  wording. Expert diagnostics remain accessible behind disclosure. Desktop and
  phone layouts support the new workflow.
- **Access1 preparation — not yet an active vendor connection:** added persistent
  person-to-user and camera-to-reader mapping, a disabled setup screen and a tested
  provider boundary. No vendor API/SDK/version has been supplied, so this release
  does not connect to Access1 or open doors. A future verified provider must submit
  a face credential through Access1's own permission flow and return its decision
  and biometric event ID. Fresh secure live evidence, confirmed liveness and
  idempotent requests are required; historical clips cannot authorize entry.
- **Upstream reliability fixes adapted to this fork:** distinct Unicode names
  without moving existing identities; atomic assignment that rejects stale or
  empty selections; asynchronous MQTT connection and guarded callbacks; atomic
  backups with writable persistent target checks; model cache excluded from HA
  backups; JSON-safe add-on strings/lists and all four review limits forwarded.
- **Enrollment repair:** restored the reference-embedding snapshot accessor used
  by the existing photo-upload flow, with regression coverage for actual uploads.

## 6.0.1 — 2026-08-13

- **Full-screen repair pass:** fixes a missing component import that could crash the
  People screen and leave the entire single-page application blank.
- **Failure isolation:** a broken screen now shows a local recovery panel instead of
  taking down navigation and every subsequent screen.
- **Responsive QA:** validates every daily, security, management and expert screen at
  desktop and phone widths, with targeted fixes for clipped controls and dialogs.
- **Reliable navigation and feedback:** expert tools remain discoverable, dependent API
  failures have retry states, and camera roles now match the server's supported values.
- **Touch and tablet polish:** larger switches, wrapping action groups and a stacked
  camera workspace prevent overlap on narrow phones and medium-size tablets.

## 6.0.0 — 2026-08-13

- **Complete product UI:** replaced the legacy monolithic interface with a responsive
  React application inspired by the clear PROJECTS navigation model, with a granite
  visual system and accessible semantic status colors.
- **Task-first navigation:** daily operation is now organized around Dashboard,
  Needs review, Events, People, Cameras, Entry, Liveness, Guests and Automations;
  calibration and engine tooling live behind progressive disclosure.
- **Commercial mobile experience:** added a real mobile drawer, touch-sized actions,
  responsive cards/tables, bottom-sheet dialogs and clip playback that stays above
  the event details on small screens.
- **Clear feedback:** loading, empty, success and error states are consistent across
  every action, while destructive or security-sensitive operations remain explicit.
- **No lost expert capability:** added curated gallery and ignored-face management,
  explicit Frigate import/export, safe merge/replace restore, body-learning handoff
  from an event, editable camera map and a visit player that advances clips in route
  order while every camera bubble remains directly selectable.
- **Cache-safe frontend:** versioned immutable UI assets are served by FastAPI while
  the HTML shell remains no-store, preventing stale Home Assistant WebViews without
  requiring private browsing.
- **Source and release guard:** the maintainable Vite/React source is committed and CI
  rebuilds it, verifies the generated add-on UI and keeps version metadata aligned.

All notable changes to FaceID. The Home Assistant app shows this file in the
update dialog; standalone users can watch GitHub releases.

## 5.3.0 — 2026-08-12

- **Safe group-photo enrollment:** FaceID no longer assumes that the largest face
  in an uploaded photo belongs to the selected person. A strong, clearly leading
  gallery match can be accepted automatically; otherwise the UI shows the photo,
  draws every eligible face and requires an explicit choice before anything is saved.
- **Honest clip retry states:** a Frigate clip that is not finalized yet is distinct
  from a readable clip containing no usable face. Unavailable clips retry three times
  at configurable intervals and remain visible in evidence as `clip_not_ready` instead
  of silently completing as “no face”.
- **Secure high-resolution intercom path:** cameras with high-resolution capture enabled
  fetch their current recording frame through the configured Frigate API—normally the
  authenticated 8971 endpoint. FaceID does not expose or require go2rtc port 1984, and
  the evidence records the `secure_live_hires` source used for the decision.
- **Release integrity:** CI now has the full tag history and refuses a stale release tag
  when shipped application files changed after that tag. Backend, UI, manifest and
  changelog version consistency remains mandatory.
- **Regression coverage:** focused tests protect multi-person enrollment selection,
  unavailable-clip classification and the authenticated high-resolution camera path.

## 5.2.1 — 2026-08-12

- **Bounded review inbox:** the verification screen keeps at most 200 representative
  crops, 12 per likely identity and 14 days. Existing oversized queues are reduced
  automatically on startup without deleting event metadata or investigation history.
- **Verify without polluting enrollment:** confirming a known person now labels and
  closes all related tasks without copying every crop into the person's reference
  gallery. Adding a training image is a separate, explicit action capped at three.
- **Visit-aware recognition:** the first sighting is an arrival, a move to another
  camera is a transition and continuing visibility on the same camera is a quiet
  presence update. Quiet updates refresh HA presence/last-seen state but do not create
  duplicate notifications, automations, AI jobs, body-training material or statistics.
- **Hard evidence limits:** investigation images are capped at 300 known and 300 other
  events, decoded-frame cache at 25 events and optional AI grids at 100. Event time,
  score and decision metadata remain after transient imagery is removed.
- **Friendlier review UI:** explains the automatic limits, uses clear primary actions,
  moves destructive options behind disclosure and provides manual cleanup feedback.

## 5.2.0 — 2026-08-12

- **Five stable product areas:** Home, Events, People, Cameras and Management replace
  the disappearing workspace navigation. Every existing capability remains available
  under a predictable task-oriented hierarchy.
- **Progressive disclosure:** everyday screens use plain language and focused actions;
  an optional expert layer reveals calibration, gallery maintenance, AI, engine and
  diagnostic tools without changing the navigation.
- **Never get lost:** each screen has a deep-linkable URL, contextual breadcrumbs, a
  reliable in-app Back action, five recently opened screens and automatic return to the
  last screen after refresh.
- **Friendlier daily use:** the Home screen provides first-run enrollment guidance or,
  once configured, direct actions for enrollment, event search, review and intercom.
  Event search hides grouping and AI internals until expert tools are enabled.
- **Responsive commercial shell:** desktop and tablet use a clear two-level hierarchy;
  phones receive a fixed five-destination bottom bar with large touch targets.

## 5.1.1 — 2026-08-11

- **Direct route navigation:** every camera bubble in the visit clip player is now a
  real touch-friendly button. Selecting it immediately stops the current clip and
  loads that exact recognition event.
- **Clear playlist state:** the active clip, fully played clips and missing Frigate
  recordings have distinct accessible states. After playback ends, the bubbles remain
  available for instant replay or investigation in any order.

## 5.1.0 — 2026-08-11

- **Temporary Guest Access:** create a guest from one quality-checked photo, limit
  recognition to a date/time window, selected cameras and an entry count, then revoke
  or delete it immediately from a friendly UI. Guest matching uses a stricter score and
  margin; liveness plus a second factor are mandatory and FaceID never unlocks alone.
- **Site map and estimated routes:** drag cameras onto a responsive site canvas, connect
  plausible transitions and see each person's last observed camera. Saved links also
  constrain live scenario and appearance-ReID paths; the UI clearly labels locations as
  estimates rather than GPS positions.
- **Anonymous traffic analytics:** camera/zone traffic share, peak hour and common
  transitions are calculated from Frigate person events without using identities or
  face images in the aggregate calculations.
- **Route clip playlist:** every visit can play its Frigate recognition clips in
  chronological camera order. The player shows route progress, advances automatically
  and skips expired/missing clips without stopping the remaining journey.
- **Operational backup:** guest templates, guest audit decisions and the site map are
  included in safe backups and restores.

## 5.0.4 — 2026-08-11

- **Camera participation from the UI:** every Frigate camera can now be enabled or
  paused directly from Camera Studio. All cameras remain enabled by default.
- **Complete pause behavior:** a paused camera is excluded from live MQTT events,
  polling, queued recognition jobs and history backfill; its stale presence state is
  cleared immediately. Manual frame inspection remains available for setup.
- **Clear operational feedback:** camera cards show active/paused status, totals and
  an “enable all” action, with confirmation after every change.
- **Persisted and compatible:** selections survive restarts, while the legacy YAML
  camera allow-list remains a fallback until an explicit UI selection is saved.

## 5.0.3 — 2026-08-11

- **Face-size control in Liveness:** every camera card now has a 24–240px visual
  threshold slider. Saving updates both daytime and nighttime minimum face size
  together with the liveness policy.
- **Explicit Intercom selection:** the Intercom screen starts with a prominent camera
  picker containing every Frigate camera and remembers the last selected camera.
- **Clear camera role:** a normal-user toggle marks or unmarks the selected camera as
  an Intercom camera. Multiple Intercom cameras remain supported and visibly labelled.

## 5.0.2 — 2026-08-11

- **Visual liveness test:** the exact frame used by the test is shown with a
  responsive face outline, detected face size in pixels and the configured minimum.
- **Useful feedback:** separate, plain-language cards show liveness confidence,
  sharpness and lighting, followed by concrete advice such as move closer, hold still,
  add front lighting or look directly at the camera.
- **Privacy-conscious preview:** test frames are kept only in memory for up to two
  minutes, served with no-store headers and never added to the face gallery.

## 5.0.1 — 2026-08-11

- **Liveness, not animals:** corrects the original requirement interpretation and
  replaces the pets screen with a dedicated anti-spoofing workspace.
- **Local print/screen protection:** a checksum-pinned MiniFAS ONNX model evaluates
  1.5× padded face crops and requires several consecutive live results. Identity is
  blocked on Intercom cameras until liveness is confirmed.
- **Per-camera policy:** choose Required, Advisory or Off. Standard distant cameras
  default to Advisory; Intercom defaults to Required and still requires a second
  factor for door control.
- **Visible evidence:** Activity, event details, Health, MQTT v1 payloads and the
  guided camera test expose liveness state and score. Suspected presentation attacks
  are stored as `spoof_suspected`, never as a recognized person. A camera or model
  failure is separately reported as `liveness_unconfirmed` instead of being falsely
  labelled an attack; Required mode still blocks identity safely.
- **Honest limits:** the UI explicitly states that RGB protection reduces common
  print and screen attacks but does not equal depth/IR certification.

## 5.0.0 — 2026-08-11

- **Friendly user management:** a dedicated everyday Users tab guides creation,
  photo selection, quality feedback, renaming and deletion. The advanced reference
  gallery remains available in the System workspace for expert maintenance.
- **Intercom mode:** configure an entrance camera from a focused screen, preview its
  current Frigate frame, require a larger face, test sharpness/lighting live and keep
  a second factor mandatory for door-control automations. Face recognition alone is
  deliberately never treated as authorization to unlock.
- **Initial animals interpretation:** this was replaced by the intended liveness and
  anti-spoofing workflow in 5.0.1.
- **Upgrade-safe data schema:** first startup creates an automatic pre-migration
  backup, applies idempotent schema migrations and reports the schema in Health.
  Backups now include camera profiles and the access-policy foundation.
- **Future role foundation:** Admin, Operator and Viewer tab policies are present and
  derived from Home Assistant Ingress identity headers. Enforcement stays disabled by
  default in 5.0 while the later user/permission editor is deliberately not exposed.
- **Safer Frigate operation:** the Health report highlights unauthenticated port 5000,
  missing credentials or disabled TLS verification; authenticated port 8971 remains
  the recommended connection.
- **Cache-safe Home Assistant update:** the versioned entry is `ui-5.0.0`, preserving
  the corrected no-leading-slash Ingress behavior introduced in 3.1.4.

## 3.1.4 — 2026-08-10

- **Versioned Ingress path corrected:** the entry no longer starts with `/`.
  Home Assistant already appends it to an Ingress URL ending in `/`; the old
  value produced a double-slash path and FastAPI returned `Not Found`.
- **Fresh document without manual cache clearing:** normal browser sessions open
  the new `ui-3.1.4` document while API requests continue to resolve from the
  stable Ingress root.
- **Regression protection:** release CI rejects a leading slash and verifies the
  exact versioned entry expected by Home Assistant Supervisor.

## 3.1.3 — 2026-08-10

- **Fresh UI in normal Home Assistant sessions:** the add-on opens a new Ingress
  document URL for this release, bypassing the stale iframe document cache that
  did not affect private browsing sessions.
- **Safe versioned entry:** the backend accepts any versioned UI alias, so an
  updated manifest cannot produce the 3.1.1 `Not Found` regression when the
  Supervisor momentarily retains the previous 3.1.2 container image.
- **Release guard:** CI now verifies that the manifest version, Ingress entry,
  backend version and embedded UI version remain synchronized.

## 3.1.2 — 2026-08-10

- **Ingress startup regression fixed:** Home Assistant opens the stable root path
  again, preventing the `{"detail":"Not Found"}` page seen after upgrading to 3.1.1.
- **Upgrade-safe compatibility route:** old versioned UI links are accepted without
  making the Supervisor entry point depend on the exact backend image version.
- **Cache protection retained:** strict no-cache response headers and the UI/backend
  version check continue to prevent stale Home Assistant WebView pages.

## 3.1.1 — 2026-08-10

- **Reliable UI upgrades through Home Assistant Ingress:** each release now opens a
  versioned ingress entry point instead of reusing the same browser document URL.
- **No reusable document validators:** the main UI is served as fresh HTML bytes with
  strict browser and proxy no-cache headers, without `ETag` or `Last-Modified`.
- **Automatic version recovery:** the UI compares its embedded version with the
  running backend and performs one cache-busted reload when they differ.
- **Visible clock and version:** the header shows a live local clock and the version
  reported by the running backend in separate mobile-friendly badges.

## 3.1.0 — 2026-08-10

- **Commercial-grade workspace UI:** daily operations, event investigation and
  system/testing are separated into remembered workspaces with distinct, restrained
  color accents on the granite interface.
- **Clear actions and feedback:** action buttons explain their result, show a busy
  state, prevent repeat clicks and report success or useful failure details.
- **Visual camera studio:** a current Frigate frame, real face-size guide, manual
  face analysis, historical accept/reject preview and an actionable quality funnel
  make per-camera minimum face size understandable and immediately effective.
- **Camera roles and honest visits:** cameras can be marked as observation, entry,
  exit, entry/exit or restricted. Nearby recognition events are grouped into visits
  and routes; arrival/departure is only claimed when the configured camera role
  supports it.
- **Home Assistant visit sensor:** every enrolled person gains a discovered 30-day
  visit sensor, with arrival, departure, duration and common-hour statistics in its
  attributes. Camera profiles are included in operational backups.
- **Responsive UX:** camera tuning, funnels, visits and action controls were tested
  at desktop and phone widths without horizontal overflow.

## 3.0.1 — 2026-08-10

- **Fresh UI after update:** the main document is now served with `no-store`, avoiding
  an older Home Assistant ingress/WebView page hiding the new Advanced recognition tab.
- **Body learning is always reachable:** every activity event now shows the
  body-learning action. When no face/name was suggested, the operator selects an
  existing person first instead of the action silently disappearing.
- **Visible version:** the header reports the running backend version, making a stale
  page or incomplete restart immediately obvious.

## 3.0.0 — 2026-08-10

- **Three evidence paths:** authoritative ArcFace identity, human-reviewed DINOv2
  body appearance with multi-event consensus, and an optional local Vision advisor.
  Body and Vision are advisory and can never establish identity or unlock a door.
- **Guided body learning:** reviewed resident material, confirmed stranger negatives,
  balanced SVM training and repeated stratified calibration reduce false matches.
- **Shared video pipeline:** clips and decoded frames are reused by face, body and
  Vision; configured hardware decode falls back safely and reports what actually ran.
- **12-cell investigation tests:** compare face, body and AI against the exact numbered
  historical frames while preserving clear evidence authority.
- **Stronger Frigate sync:** durable dismissals, retry/failure details, deletion
  awareness, connection diagnostics and serialized changes.
- **Full operational backup:** gallery, reviewed body material/status, audit history, learning
  runs, settings and sync state; credentials, clips and caches stay excluded.
- **Self-checks and responsive UX:** persistent-storage, queue, decoder and model
  health plus a granite advanced screen verified on desktop and mobile. Executable
  classifier files are deliberately rebuilt rather than accepted from an upload.


## 2.1.1 — 2026-08-10

- **Safe upgrades:** existing Home Assistant installations now receive media-cache
  defaults even when their older `options.json` does not yet contain the new 2.1
  fields, preventing a `null` value from blocking add-on startup.

## 2.1.0 — 2026-08-10

- **Learning Center:** a guided, non-destructive gallery coach explains blurry,
  poorly lit and near-duplicate references; bounded Frigate history learning can
  be monitored and cancelled without silently enrolling anyone.
- **Controlled Frigate gallery sync:** operators can preview and explicitly select
  face images to import or export. Imported images are detected and embedded again,
  names are normalized safely, and a durable ledger prevents duplicate transfers.
- **Reliable clips on mobile and ingress:** clips are fetched once into a bounded
  local cache and served with proper HTTP Range support. If an event clip is absent,
  FaceID reconstructs it from Frigate recordings; the UI reports a real absence and
  offers download when a browser cannot decode the MP4.
- **Clear evidence boundaries:** event details visually separate face identity from
  cross-camera appearance hints and optional AI descriptions. Only the face decision
  and operator review can establish identity.
- **Safer calibration:** preliminary tuning and security validation are now distinct.
  The UI shows known/stranger balance and does not imply security-grade evidence
  before 100 independent events including at least 30 of each class.
- **Lower memory use:** recording analysis keeps compressed candidate frames instead
  of retaining many full-resolution 4K arrays in RAM.
- **Mobile activity redesign:** recognition rows become readable event cards, the
  navigation scrollbar is hidden, and the clip player remains above the image modal.

## 2.0.1 — 2026-08-10

- **Correct local-time activity chart:** hourly person statistics now use the
  browser's IANA timezone (including daylight-saving rules) instead of the add-on
  container timezone. Bar direction is isolated from the Hebrew RTL layout, so bar
  length always grows consistently with the displayed count.
- **Mobile clip player:** event clips now open from an explicit play button in a
  second top-layer modal above the event image. Closing pauses playback, removes the
  media source and leaves the event review open underneath.

## 2.0.0 — 2026-07-27

- **Investigation center:** filter all recognition events by text, person, decision,
  date and time. Open an event to see its face image, explanation, gallery references
  and an inline Frigate clip when the recording still exists.
- **Fast, accountable review:** large correct/other/unknown actions, undo, reviewer
  attribution and append-only review history. HA actions can submit reviews over MQTT.
- **Person profiles:** last location/time, totals, confidence, camera/hour charts,
  verified accuracy, weak events and gallery coaching.
- **System Doctor:** simple seven-day camera quality cards plus Frigate connection
  diagnostics and setup advice.
- **Safer Frigate connection:** authenticated port 8971, TLS verification and automatic
  session renewal are supported and recommended. Port 5000 is compatibility-only.
  Media is proxied so browser clients never receive Frigate credentials.
- **Home Assistant tools:** central MQTT event entity, automation wizard and an
  actionable-notification blueprint with snapshot and review buttons.
- **Calibration, AI and privacy:** day/night cohorts, factual daily summaries, a hard
  rule that AI never decides identity, separate evidence retention, immediate pruning
  and full person-history deletion support.
- **Granite UI:** responsive Hebrew event viewer, profiles, health and privacy screens.

## 1.0.2 — 2026-07-27

- **Visual activity verification:** every Activity event now shows its captured face,
  opens a larger preview on click, and clearly explains when an old Frigate image has
  expired.
- **Durable evidence thumbnails:** new recognition events keep a compact local review
  image for the same retention period as the audit, so calibration labels can be based
  on what was actually seen instead of a name and score alone.
- **Granite theme:** the blue dashboard palette has been replaced with neutral dark
  granite surfaces; green, amber and red are reserved for meaningful status.

## 1.0.1 — 2026-07-27

- **Friendly Hebrew dashboard:** a new home screen shows real person photos, last seen
  camera/time, today and weekly activity, average confidence and recent recognitions.
- **Simpler workflow:** clear Hebrew navigation, onboarding guidance, a friendlier review
  queue, plain-language activity decisions and advanced thresholds hidden by default.
- **Person statistics:** total, daily, 7/30-day appearances, average confidence, last and
  most frequent camera are calculated from finalized recognition events.
- **Home Assistant person devices:** six MQTT-discovered entities per enrolled person
  expose location, last-seen timestamp, recent presence, daily/total counts and average
  confidence, with richer statistics as attributes.
- **Safer calibration:** processing events cannot be labelled, and FaceID no longer shows
  an invented recommendation before real labelled evidence exists.

## 1.0.0 — 2026-07-27

- **Recorded-clip evidence:** finished events are sampled across diverse frames, all
  faces are quality-scored, and the relevant face track is selected before consensus.
- **Hardware backends:** automatic CPU, CUDA or OpenVINO provider selection with
  provider details in the health endpoint.
- **Durable processing:** snapshot and clip jobs survive restarts and retry safely.
- **Measured calibration:** Activity labels complete events and reports TAR/FAR/FRR
  globally, by camera and by person, with target-FAR-safe threshold recommendations.
- **Cross-camera scenarios:** visits require a confirmed identity or short-lived
  appearance hint. Appearance Re-ID never becomes a face identity verdict.
- **Automation API v1:** stable MQTT event/scenario payloads, Home Assistant device
  triggers, optional asynchronous webhooks and cooldown.
- **Optional local AI context:** Ollama-compatible descriptions, tags and semantic
  Activity search. AI is explicitly barred from identifying people.
- **New Activity and Calibration UI** with evidence, scenarios and ground-truth labels.

## 0.7.0 — 2026-07-27

- **Multi-frame decisions:** a person is published only after distinct frames agree.
- **Open-set safety:** recognition and ignore decisions require a configurable lead over
  the runner-up; `unknown_threshold` now creates a real unknown/ambiguous boundary.
- **Persistent audit:** SQLite records event verdicts and the evidence behind them, with
  configurable retention and a read-only `/api/audit` endpoint.
- **Safer integration:** Frigate write-back is opt-in by default and also applies to
  manual assignment/backfill paths.
- **Durability and privacy:** gallery metadata uses atomic replacement, nested person
  deletion is safe, and the web server exposes only JPEG media instead of all of `data/`.
- Dependency versions are pinned and decision/audit/gallery regression tests run in CI.

## 0.6.13 — 2026-07-26

- **Log messages are English now.** README, UI, docs and changelog were English while the
  service logged in German — so anyone reporting a problem had to translate their own log
  first, and the diagnostic lines added in 0.6.10–0.6.12 were unreadable for most of the
  people they were written for. All user-facing log output is now English. (Code comments
  stay German; they are for whoever edits the source, not for whoever runs it.)

## 0.6.12 — 2026-07-26

- **"No face found" now says which kind.** The log distinguishes *a face was detected but
  it is too small* (reporting its pixel width, the `min_face_px` limit and the snapshot
  dimensions) from *no face at all* — two very different problems. Too small points at
  Frigate's `snapshots.height` or camera distance; none at all points at viewing angle or
  light. Previously both produced the same line, leaving nowhere to start.

## 0.6.11 — 2026-07-26

- **New LOG tab.** The service log is now visible in the web UI — the last 500 lines,
  refreshing every 5 seconds, with a warnings-only filter and a copy button for pasting
  into a bug report. Home Assistant app users had the app's log tab; standalone and
  container users had to reach for `journalctl` or `docker logs`, which is exactly the
  wrong moment to switch to a terminal when you are trying to find out why nothing is
  being recognised. Noise from the inference library is filtered out.

## 0.6.10 — 2026-07-26

- **Fixed: polled events could be processed twice.** The finalizer clears an event from
  memory once it is done, so the poller then saw a fully processed MQTT event as new and
  ran it again — while logging the untruth "never announced by MQTT". It now remembers
  the last 1000 event ids it handled.
- **The log no longer goes silent when nothing is recognised.** Events without a usable
  face are the normal case (back to camera, too far away), but they were dropped without
  a word — making a healthy install look identical to a broken one. Both "no snapshot"
  and "no face >= min_face_px" are now logged. Measured here: over 19 hours, 17 of 20
  events held no face at all, and the log said nothing about any of them.

## 0.6.9 — 2026-07-26

- **Fixed: no Home Assistant entities unless you listed your cameras.** An empty
  `cameras` list means "process every camera" — but MQTT discovery looped over exactly
  that empty list, so it announced nothing. Anyone running the default configuration got
  no sensors at all. FaceID now asks Frigate for the camera list when none is configured,
  and additionally announces a camera the first time it sees an event from it. Reported
  in the community thread; it never showed up here because our own config lists cameras
  explicitly.
- **New: `frigate_topic_prefix`** (default `frigate`). The subscription was hard-coded,
  so a Frigate instance with a custom `mqtt.topic_prefix` was silently never heard.
- **Startup now says whether Frigate is reachable**, lists its cameras, and warns about
  configured cameras that do not exist there. "It recognises nothing" and "nothing ever
  arrives" were indistinguishable in the log before.

## 0.6.8 — 2026-07-25

- **Hotfix: the web UI stayed blank after 0.6.6.** The new "photos averaged per match"
  field declared a `const tk` that already existed for the set-aside limit — a
  `SyntaxError` that stops the entire script from loading, so the whole page died, not
  just Settings. CI now runs `node --check` over the inline script, so a broken UI can
  no longer be released.
- **Fixed: the header showed `queue 0` while faces were waiting.** It reported the size
  of the internal processing queue, not the review queue. The review count is now what
  it says it is; the internal one moved to `processing`.

## 0.6.7 — 2026-07-25

- **New: `poll_interval`** — optionally also poll Frigate's event API instead of relying
  on MQTT alone. Events created through Frigate's API are not tracked objects and never
  appear on `frigate/events`, so FaceID never saw them. A common case is a camera's own
  person detection wired up as a reliability bridge: on one installation that was ~22
  events per day at the front door, of which 12 in 20 held a usable face — roughly
  doubling the events FaceID could learn from. Off by default; 30 seconds is sensible.
- Polled events run through the same pipeline. They carry no bounding box, so their
  snapshot is the full frame rather than a person crop — face detection copes, and the
  clip path (sharper reference photos) applies as usual.

## 0.6.6 — 2026-07-25

- **`match_top_k` is now adjustable in Settings** ("Photos averaged per match"). It was
  config-file only, yet it turns out to be the single biggest lever on recognition — and
  the sensible value depends on your gallery.
- Measured on a real 128-photo gallery (leave-one-out, so with ground truth), lowering it
  from 3 to 1 nearly doubled correct recognitions (36 → 65) with **zero** misassignments,
  and *widened* the margin to the runner-up. The reason: the score averages the k best
  matching photos, so a person whose references cover many different angles gets dragged
  down by her own less similar photos — punishing exactly the well-covered people.
- The practical probe now excludes **self-hits**: an event whose face is already in the
  gallery scores ~1.0 and measures nothing. It flattered small k badly — after excluding
  them on a k-independent basis (highest single similarity, not the k-mean), the honest
  comparison on one identical test set is 90% / 93% / 100% recognised for k = 3 / 2 / 1.
- The imbalance concern behind top-k was checked, not assumed: strangers (ignore anchors)
  peaked at 0.19 against a 0.50 threshold at every k, and no wrong person ever crossed
  the threshold. Measure your own with `scripts/measure-recognition.py` before changing.

## 0.6.5 — 2026-07-25

- **Reference photos now remember where they came from.** Assigning a face used to keep
  only the crop and the embedding, throwing away camera and event time — so it was
  impossible to tell whether somebody was enrolled from one camera only. `meta.json`
  now carries a `sources` entry per photo (existing photos stay as they are, marked
  unknown).
- **coverage.py reports camera spread** and flags "only ever seen at one camera", which
  matters more than photo count: a different camera means a different angle, height and
  light.
- **Fixed a misleading warning.** "No night shot" was reported for every person, but
  where motion-triggered lights switch on, the camera records in colour at night and no
  IR frame ever exists. Missing IR shots are now only flagged for cameras that actually
  produce greyscale, derived from the gallery instead of assumed.

## 0.6.4 — 2026-07-25

- **New: `scripts/coverage.py`** — per person, how well is she actually covered and what
  is missing? Reports photo count, diversity (mean pairwise similarity), viewing angles
  estimated from the landmarks (frontal / half / profile), day vs night/IR shots, and a
  leave-one-out self test — then names the concrete gap ("no frontal shot", "no night
  shot", "too few photos").
- **New: `scripts/measure-recognition.py`** — did enrolling actually help? Compares the
  current gallery against an older one (an unpacked backup) via leave-one-out, plus a
  practical probe against recent Frigate events.
- The self test is deliberately harsh and pessimistic on small galleries — with five
  varied photos, each has to hold up against four entirely different situations. It is
  only reported as a defect from eight photos up, and a low value means "these photos
  reinforce each other weakly", not "this person is not recognised in practice".

## 0.6.3 — 2026-07-25

- **Fixed: review cards showed the wrong date.** A face was stamped with the moment
  FaceID processed it, not the moment it happened — so a history scan over four weeks
  labelled every card with today's date. Cards now carry the Frigate event time and the
  UI prefers it. Existing cards can be repaired with
  `python scripts/backfill-event-ts.py` (pulls the real time via the stored event ID).

## 0.6.2 — 2026-07-25

- **History scan can recover missed events** (`python -m app.backfill --rescue`). When the
  detect snapshot holds no usable face, the event clip is scanned instead — measured over
  180 events, about one in five yields a face that the normal scan misses entirely.
- **Quality gate calibrated against real data, not intuition.** A first run put 308 faces
  into the review queue, most of them useless: back-of-head shots, motion blur, and
  outright false positives (a church spire scored 0.57). Sorting 74 finds by detection
  score showed a clean split — below ~0.8 it is mostly junk, above it mostly real faces.
  Rescue therefore requires **0.85** by default (`--rescue-min-det`), which cuts the yield
  to roughly a seventh and leaves the usable finds.
- Deliberately **no** filter on gallery match score: a stranger's face scores low by
  definition, and enrolling strangers is what the queue is for. Also no pose filter —
  measurement showed working galleries are full of profile shots (median frontality 0.55),
  so filtering those would discard good references.

## 0.6.1 — 2026-07-25

- **Sharper reference photos now actually land.** 0.6.0 sampled a handful of timestamps
  from the recording and hoped one of them held the face — on real events that worked
  only about one time in six, because Frigate picks its snapshot from a moment we cannot
  know. FaceID now pulls the event clip once and scans frames across it instead: same
  ~2x larger faces, but four times as often (measured 4/6 vs 1/6 on the same events).
- **Fixed: the wrong face could veto a good frame.** With several people in view, only
  the *largest* face in a frame was compared against the original — if that was somebody
  else, the whole frame was discarded even though the right person was in it. All faces
  in a frame are now checked and the best identity match wins.

## 0.6.0 — 2026-07-23

- **Sharper reference photos (new default)**: faces entering the review queue — live and
  via the history scan — are now re-fetched from Frigate's *recording* instead of the
  downscaled detect stream. Across a dozen real events faces came out about twice as
  large (84px → 178px), which means better recognition and far clearer separation between
  real duplicates and same-person-other-angle. Candidate frames are sampled across the
  event and each must match the original face, so with several people in frame the wrong
  one cannot be enrolled. Live recognition keeps using the fast snapshot path. Toggle:
  **Settings → Sharper reference photos** (`hires_enroll`).

## 0.5.6 — 2026-07-23

- **Honest hover highlight.** Hovering a set-aside photo used to outline its three closest
  matches in green and claim they were duplicates — misleading, since a photo removed for
  the photo limit is merely similar (same person, other angle), not a duplicate. Now the
  photo it actually duplicates is outlined bright green, merely-similar photos get a grey
  outline, and **every marked photo shows its similarity %** so you can tell the two
  apart. The tooltip text matches the real reason it was set aside.

## 0.5.5 — 2026-07-23

- Hotfix: a broken code path made /api/persons return 500 right after 0.5.4 (the
  set-aside partner was referenced before being read). Person list works again.

## 0.5.4 — 2026-07-23

- **Detects true duplicate images**, not just similar faces: a perceptual-hash pass now
  finds photos whose *image* is identical to another one (e.g. the same crop stored
  twice). These could never be caught by face-similarity — for the model they look like
  two different faces — which is why visibly identical tiles survived earlier passes.
- **Fixed the hover highlight on set-aside photos**: it now always highlights the photos
  it was considered a duplicate of (the exact partner is recorded when trimming, plus the
  closest matches), instead of silently showing nothing when similarity fell below a fixed
  threshold.

## 0.5.3 — 2026-07-23

- Hover-highlight on set-aside photos now uses the same sensitivity as duplicate removal,
  so hovering a trimmed photo highlights only its genuine near-duplicates — not every
  same-person photo. Previously the 0.45 highlight lit up most of a person's gallery on
  noisy camera crops, making everything look like a duplicate.

## 0.5.2 — 2026-07-23

- **Duplicate removal now works on camera data**: small low-res crops make even
  near-identical faces score only ~0.66 similar (a phone photo would be 0.95+), so the
  old 0.75 floor never triggered. The sensitivity range is now 0.50–0.95 (default 0.65)
  with a **live preview** of how many photos would be set aside as you adjust it.

## 0.5.1 — 2026-07-23

- **Remove duplicates** (Settings): scans all persons and sets aside photos that are
  near-identical to one you already have — they add nothing to recognition. Adjustable
  duplicate sensitivity; the more redundant of each pair is moved (restorable). Diversity
  is what makes recognition robust, not photo count. Fixed lingering 'add-on' wording in
  the UI (Home Assistant calls them apps).

## 0.5.0 — 2026-07-23

- **Set-aside photos no longer grow unbounded**: FaceID now keeps only the most recent
  `trimmed_keep` trimmed photos per person (default 10, adjustable in Settings) and
  deletes older ones, plus a **clear all** button per person. Recognizing a face live
  never adds to the gallery — only manual assign/upload does — so day-to-day use costs
  no extra storage. See docs/trimming.md.

## 0.4.9 — 2026-07-23

- Hovering a set-aside (trimmed) photo now highlights the active reference photos it is
  most similar to — so you can see at a glance which photos it was considered a duplicate
  of.

## 0.4.8 — 2026-07-23

- Added a dedicated **docs/trimming.md** explaining the photo-limit behaviour in depth
  (why, the exact most-redundant selection rule with numbers, restore/curate workflow),
  linked from a "Learn more" link in the set-aside section and from the README.

## 0.4.7 — 2026-07-23

- Trimmed (set-aside) photos are now clearly distinguished: shown desaturated and dimmed
  under a "SET ASIDE" label, and full-colour on hover, so they read as archived rather
  than active reference photos.

## 0.4.6 — 2026-07-23

- Clearer Settings: the save button is now "SAVE SETTINGS" (it saves the thresholds and
  the photo limit together) — the photo-limit field only applies when you press it.

## 0.4.5 — 2026-07-23

- **Adjustable photo cap in Settings** (`max_faces_per_person`): lowering it trims every
  person down to the new limit immediately (most-redundant photos set aside, restorable),
  so the trimming behaviour is easy to see and control. Documented in the README.

## 0.4.4 — 2026-07-23

- **Transparent photo trimming**: when a person exceeds the photo limit, the removed
  reference is no longer silently deleted — it is set aside and shown on the person card
  with a short reason (most similar to the rest, so diverse angles are kept), plus
  one-click **restore** or delete. The eviction already preferred redundant over unique
  photos; now you can see and undo it.

## 0.4.3 — 2026-07-23

- **Self-healing gallery**: on startup, persons whose reference filenames collided in
  pre-0.2.1 data (duplicate names, embedding/image count mismatch) are repaired
  automatically — filenames become unique and 1:1 with embeddings, so backups and the
  UI stay consistent. Recognition data is never touched.

## 0.4.2 — 2026-07-23

- Fix: the Download-Backup link and file-upload labels now match the button styling
  (the .act/.ghost styles only applied to <button> before).

## 0.4.1 — 2026-07-23

- **New Settings tab** — matching thresholds (recognition, unknown, suggestion, cluster,
  ignore) are now live-editable sliders, and backup/restore lives here instead of on the
  Persons tab. Edits are stored in `data/settings.json` and override config / app
  options, so they persist across restarts and updates.
- **Built-in daily auto-backup** (optional): enable it, choose the hour and how many to
  keep — runs inside FaceID, no external cron needed. App options and a documented
  host-cron / HA-automation alternative included.

## 0.4.0 — 2026-07-23

- **Backup & restore**: download your whole gallery (persons + ignore anchors) as a
  `.tar.gz` from the Persons tab, and restore it later — either **replace** everything
  or **merge** in only what's missing. Path-traversal-safe. Your face data is the one
  irreplaceable thing here, so now it's one click to safeguard.
- **Removed the Recognitions tab** — it was an in-memory, since-restart-only list that
  never persisted; Frigate's Explore (with the names FaceID writes back) covers "who
  was seen when" far better.

## 0.3.2 — 2026-07-23

- **Configurable suggestion threshold** (`suggest_threshold`, default 0.40): controls
  when an unknown face is grouped into a "Looks like <person>" suggestion. Available as
  an app option too.
- **Jump-to-person dropdown** on the Persons tab (shown once you have more than a few
  people) — pick a name to scroll straight to that person.

## 0.3.1 — 2026-07-23

- **Smarter review queue**: unknown faces that resemble an enrolled person are now
  grouped into one **"Looks like <name>"** card with a single **ASSIGN ALL** button —
  no more assigning the same person cluster by cluster. The person dropdown is
  pre-selected to the suggestion, and each face has a ✗ **"not this person"** button to
  pull it out if it doesn't belong. Remaining unrecognized clusters keep their own
  dropdown, pre-selected to the best guess.
- **Grouped person dropdowns**: every person picker is now split into ★ Favorites and
  Others, alphabetically sorted.

## 0.3.0 — 2026-07-23

- **Favorites & sorted person list**: mark people as favorites with the ★ button on
  their card. The Persons tab now groups into **Favorites** and **Others**, each sorted
  alphabetically — so the household members you care about stay at the top.

## 0.2.9 — 2026-07-23

- **Fix: tab content race** — switching tabs while a fetch was still in flight
  could let the finishing request overwrite the newly opened tab (e.g. freshly
  detected unknown faces appeared under the Ignored tab). Each view now only
  renders if its tab is still active.

## 0.2.8 — 2026-07-22

- **Fix: fresh installs and updates crashed on start** (`ImportError:
  find_face_padded`) — a helper in `engine.py` (padded retry for close-up portrait
  detection, used by photo upload and CLI enrollment) was missing from the published
  sources. Thanks @KoenvanH for the report (#1). The release process now runs an
  import-consistency check so this class of error can't ship again.

## 0.2.7 — 2026-07-22

- Release an ignored group directly into a **new** person: the Ignored tab got the
  same "…or new name" field the unknown queue has.

## 0.2.6 — 2026-07-22

- Tooltips on every button, icon and control — tab navigation, cluster actions,
  ignore-group curation, backfill and person management all explain themselves
  on hover now.

## 0.2.5 — 2026-07-22

- **Curatable ignore groups**: anchors now carry a persistent group (existing anchors
  are migrated automatically). You can merge groups, move selected anchors between
  groups, and assign wrongly ignored faces directly to a real person — auto-learned
  anchors join the group of their best-matching anchor, so groups converge on real
  identities over time. Select tiles for partial actions, or apply to a whole group.

## 0.2.4 — 2026-07-22

- **Ignored tab groups anchors by person** (same clustering as the unknown queue),
  with per-group actions: restore a whole group to review or delete it. Groups show
  auto-learned counts and the original person name for "ignore person" entries.

## 0.2.3 — 2026-07-22

- **Ignore anchors now learn**: when an ignored person reappears with a changed look,
  the new appearance is added as an additional anchor automatically — so they stop
  resurfacing in the unknown queue over time. Guardrails: only on unambiguous matches
  (similarity ≥ ignore_threshold + 0.1 AND a clear margin over every enrolled person),
  near-duplicate anchors are skipped, and auto-learned anchors are visibly marked
  "auto" in the Ignored tab (delete anytime). Disable with ignore_learning: false.

## 0.2.2 — 2026-07-22

- Ignored faces now live in their own **IGNORED tab** instead of a section at the
  bottom of the Unknown tab.

## 0.2.1 — 2026-07-22

- **"Ignore person" button** on person cards: stop tracking an enrolled person in one
  click — all their reference faces become ignore anchors (reversible via the Ignored
  section). No more manual unassign-then-ignore round trips.
- Fix: reference filenames could collide when many faces were added within the same
  millisecond (bulk uploads), silently overwriting each other.

## 0.2.0 — 2026-07-22

- **Ignore list**: the "ignore" action on unknown faces now keeps the face as a
  negative anchor — an ignored person is never notified, never matched to a known
  person and never resurfaces in the review queue. No more dummy persons for people
  you simply don't want to track. Manage them in the new "Ignored" section
  (restore to review or delete). "Discard" remains for garbage crops.
- **Fairer matching**: person score is now the mean of the top-k (default 3) most
  similar reference images instead of the single best one — a person with many
  photos no longer wins borderline matches on a lucky outlier. Note: absolute
  scores drop slightly; if known people start landing in review, lower
  `match_threshold` a notch.
- **Per-person photo cap** (default 40): adding more drops the most redundant
  reference, keeping galleries balanced.
- New config options: `match_top_k`, `max_faces_per_person`, `ignore_threshold`.

## 0.1.6 — 2026-07-22

Initial public release.

- Face recognition for Frigate person events (InsightFace `buffalo_l`:
  SCRFD detection + ArcFace embeddings, CPU-only)
- Review UI: auto-clustered unknown faces (DBSCAN), one-click assignment,
  bulk "apply suggestions", full-snapshot lightbox, move faces back to review
- One-click camera history scan (backfill) with live progress
- Photo upload and CLI folder enrollment; robust detection for close-up portraits
- Frigate write-back: `sub_label` on live recognitions, retroactively via the
  history scan, and when assigning a face in the review UI
- Home Assistant: MQTT discovery sensors per camera with presence window
  (`Alice, Bob` → `nobody`), `faceid/event` topic for automations
  (exactly one message per Frigate event and person)
- Configurable MQTT topic prefix/client id for multi-instance setups
- Optional HTTP Basic Auth for standalone installs (app uses HA ingress)
- Home Assistant app (amd64/aarch64, ingress, AVX pre-flight check)

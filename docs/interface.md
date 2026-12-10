# FaceID HOMEii workspace (7.0.0)

The interface follows the user's actual HOMEii Analytics workspace: one compact
operator bar, a contextual workspace selector and a full-height evidence/queue
layout. Graphite surfaces, turquoise accents, locally bundled Heebo, thin borders
and compact Hebrew RTL follow the same reference.
Existing React components and APIs remain the foundation. Fonts use SIL OFL.

## Everyday use

Four primary destinations: Home, Activity, People and Cameras. Home pairs a
compact event queue with a large evidence viewer and inline playback. Activity groups the timeline,
items requiring review and face search. People retains gallery and access data.
Cameras offers the live preview and one Setup and check action per camera.
Settings groups configuration and service tools. Hardware gauges and calibration
remain available there, without floating diagnostic instrumentation during daily use.
Existing hash URLs, search and keyboard navigation remain supported.

When role enforcement is enabled, navigation and available actions follow the
verified Home Assistant account. Restricted viewers can inspect permitted events
without being offered enrollment or administration controls. The server checks
the same operations; hiding a button is not the authorization boundary.

## One camera journey

1. Purpose: load the current profile before presenting it. A role-only save uses
   the existing admin-protected endpoint and preserves security/source settings.
2. Image: wait for an actual loaded picture before accepting geometry. Probe
   recommendations can be applied automatically; entering advanced configuration
   disables that automatic write so explicit selections cannot be overwritten.
3. Recognition check: show fresh results for this camera and this test session.
   An empty run or unavailable results never becomes a successful test. Advanced
   result details retain match score and liveness information.

The test inhibits new Access1 delivery for its camera. Concurrent active tests,
stale stop requests and starting while a POST is already in progress are refused.
A test is a recognition check; it is not proof that a physical door opened.
The event view distinguishes controller acknowledgement from explicit matched
physical-open confirmation. Automatic checks do not lower thresholds or enroll people.

## Optional technical controls

Connection/decoder settings, face-size measurement and single-image capture live
under advanced details in the camera journey. Statistical gallery calibration,
full captures, runtime health, resources, integration management and legacy routes
remain reachable from settings. No separate daily laboratory navigation is needed.

## Registration through messages

Settings contains one registration page for Telegram and WhatsApp, authorized
registrars, connection status and recent registrations. Credentials are masked;
blank credential inputs preserve the current values. Both channels are disabled
until explicitly configured by a verified Home Assistant administrator.

The Hebrew conversation collects a person or guest's details and face photos,
then shows a summary for explicit confirmation. FaceID account permissions and
Access1 entry requests have separate outcomes. A pending request is never shown
as an applied door permission. Creating a face identity does not create an HA
login. The current Access1 connection has no user/grant write API; actual external
permission provisioning remains dependent on that integration.

## Verification

Component tests cover navigation, settings retention, unavailable data and session
ownership. Real Edge checks use synthetic API fixtures at 1360, 390 and 320px,
including empty/error states, event dialogs and the complete camera journey.
Fixtures test interface behavior; actual cameras, HA and Access1 need site acceptance.

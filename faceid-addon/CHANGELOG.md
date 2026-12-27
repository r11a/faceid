## 8.0.1 · Home Assistant

**Field testing · AMD64 · Manual migration**  
[Setup and verification](https://github.com/r11a/faceid/blob/v8.0.1/faceid-addon/DOCS.md) · [מדריך בעברית](https://github.com/r11a/faceid/blob/v8.0.1/docs/guide-he.md) · [7.x archive](https://github.com/r11a/faceid/tree/archive/7.x)

### What changed

| Area | Behavior in 8.0.1 |
| --- | --- |
| Returning to the door | Two full seconds of observed empty area allow a new attempt. The return requires fresh identity, liveness and authorization. |
| Duplicate requests | Remaining in view, losing video or splitting a track does not qualify as a new visit. Timeline grouping no longer suppresses a genuine return. |
| Access1 | Result checks follow the original request time. Missed checks are skipped. A pending response cannot authorize the Home Assistant output. |
| Recognition | Entry 8 uses Metrika detection, Intel landmarks and 0095 identity vectors, plus Facenox liveness. An independent second reference and three distinct live samples are required for entry. |
| Recovery | A stalled GPU recovery attempt leaves CPU inference available with a warning. The active inference watchdog remains in place. |

### Before upgrading

- This release targets an Intel GPU with OpenVINO on AMD64. Recognition thresholds are unchanged. Scores across the two model families are not directly comparable.
- The new add-on uses `faceid_door8` and a separate 256-dimensional gallery. Preserve the 7.x backup and rebuild from authorized originals. Review references and exclusions before commissioning.
- Start manually. Access1 is off by default. Verify the camera, door, approved users and receipt automation with physical outputs isolated. Only one system should control entry.
- This is a source release. The build retrieves pinned artifacts and verifies their checksums. Commercial image clearance remains pending. See [model notices](https://github.com/r11a/faceid/blob/v8.0.1/scripts/entry_shadow/MODEL_NOTICES.md).

### Verification

The release checks cover repeated approaches, continuous presence, video loss, controller timeouts, gallery validation and UI behavior. Confirm actual door timing and repeated returns at each site. A controller receipt alone cannot establish that the lock released.

[Previous releases](https://github.com/r11a/faceid/releases/tag/v7.10.3) · [7.x changelog](https://github.com/r11a/faceid/blob/archive/7.x/CHANGELOG.md)

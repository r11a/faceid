# FaceID 8.0.1 · Commissioning

**Manual setup for controlled field testing** · [Release notes](https://github.com/r11a/faceid/releases/tag/v8.0.1) · [עברית](https://github.com/r11a/faceid/blob/v8.0.1/docs/guide-he.md)

## Installation and migration

The supported 8.0.1 target is FaceID 8 Private Door, slug `faceid_door8`, on amd64 with an OpenVINO-compatible Intel GPU. Startup is manual. The old `faceid` slug, the isolated preview and a locally installed private add-on each have separate Supervisor storage. Adding a GitHub repository does not convert an existing local installation.

1. Preserve a verified backup, access through another method and the original 7.x gallery. The archived version is available at [archive/7.x](https://github.com/r11a/faceid/tree/archive/7.x).
2. Prepare a separate gallery from authorized original images offline using [import_gallery](https://github.com/r11a/faceid/blob/v8.0.1/scripts/entry_shadow/addon_runtime.py). Review rejected references and exclusion groups. Entry 8 uses 256-dimensional vectors and cannot use legacy vectors. A fresh, empty install cannot control a door.
3. Provision the audited gallery under `/data/faceid8-door` in the new add-on's own volume. Startup requires the correct identity-space marker and a successful migration report. Never fabricate those files or copy controller credentials into the repository.
4. Test offline with outputs isolated. Before enabling Access1, ensure exclusive operation, verify the camera and door assignment, pair the new instance and check the authorized users and automation. Never run two door controllers for the same entrance.

## Acceptance checks

- With door output isolated, check live frames, mandatory liveness and the intended Access1 pairing. Confirm that missing video, unconfirmed responses and unapproved identities cannot enable the output.
- During supervised commissioning, confirm a single request during continuous presence. Leave the entire camera area for three seconds to allow two full seconds of observed empty frames. Check that returning requires new evidence.
- Compare controller receipts with actual lock behavior. Keep alternate entry available. If rollback is necessary, stop the new controller before restoring the previous installation from its own backup.

## Model provenance

The repository build fetches pinned models from their publishers at build time. Review the [model notices](https://github.com/r11a/faceid/blob/v8.0.1/scripts/entry_shadow/MODEL_NOTICES.md). Commercial image clearance remains pending.

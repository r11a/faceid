# FaceID · 8.0.1

Local face recognition and event review for **Home Assistant**. Follow a visit from the first camera frame to the recorded clip and, where enabled, the Access1 decision.

[**Release notes**](CHANGELOG.md)　·　[**Setup guide**](faceid-addon/DOCS.md)　·　[**מדריך בעברית**](docs/guide-he.md)　·　[**7.x archive**](https://github.com/r11a/faceid/tree/archive/7.x)

> **Field testing** · AMD64 with Intel GPU · Manual migration<br>
> Keep a backup of 7.x. Entry 8 needs a separately audited gallery before it can start.

## Daily use

| | |
| --- | --- |
| **Live gallery** | Review faces as they appear. Select the name to manage identity or the image to view available Frigate footage. |
| **Timeline** | Browse a day, filter by camera or open a person’s history to see individual visits. |
| **Entry** | Require a second reference, three distinct live frames and a confirmed Access1 result. Access1 is off by default. |

### Returning to the door

After two full seconds of observed clear space, a returning person can make a new attempt. Each return requires fresh evidence. Remaining in view or losing the video signal does not reset the visit.

## Choose your path

- **Commissioning Entry 8** · [Hardware, gallery migration and safe verification](faceid-addon/DOCS.md)
- **Running 7.x** · [Last release](https://github.com/r11a/faceid/releases/tag/v7.10.3) · [Archived source and Standalone](https://github.com/r11a/faceid/tree/archive/7.x)
- **Developing** · [Source map and build checks](docs/README.md) · [CI](https://github.com/r11a/faceid/actions/workflows/ci.yml)

---

[Project license](LICENSE) · [Model sources and notices](scripts/entry_shadow/MODEL_NOTICES.md) · [Checksums](faceid-addon/licenses/manifest.sha256)

This source release excludes model weights and site data. Commercial clearance for the assembled image remains pending.

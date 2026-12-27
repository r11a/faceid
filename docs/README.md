# FaceID 8 · Developer guide

[Overview](../README.md) · [Commissioning](../faceid-addon/DOCS.md) · [Release notes](../CHANGELOG.md)

| Path | Purpose |
| --- | --- |
| [faceid-addon](../faceid-addon) | Home Assistant build context and fixed Entry 8 door flags |
| [app](../app) | Shared backend and controller integration |
| [scripts/entry_shadow](../scripts/entry_shadow) | Entry 8 engine, gallery audit, private offline packager and tests |
| [frontend](../frontend) | React UI and Vite build |
| [tests](../tests) | Backend, packaging and controller regression checks |

## Build and verify

Use Node 24 and Python 3.12 in a clean development environment. Run from the repository root on Linux.

```sh
(cd frontend && npm ci --ignore-scripts && npm test && npm run build)
bash scripts/sync-addon.sh
python -m pip install -r requirements.txt openvino==2025.4.1 httpx==0.28.1 pytest==8.4.2
python -m pytest -q tests scripts/entry_shadow
```

The shared library also supports legacy integrations. The sync step enables the Entry 8 door constants in the add-on and copies its runtime modules. Use the [add-on Dockerfile](../faceid-addon/Dockerfile) for deployment. The [CI workflow](../.github/workflows/ci.yml) validates the packaged application without network access or a real controller.

Never commit a private build, gallery, credentials or recordings. Check the [model inventory](../scripts/entry_shadow/MODEL_NOTICES.md) before packaging. Historical implementation notes in this directory may describe earlier releases. Use the commissioning guide for 8.0.1.

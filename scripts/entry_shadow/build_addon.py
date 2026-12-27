"""Assemble the separate HA add-on source for local, isolated Entry 8 evaluation."""

import argparse
import hashlib
import zipfile
from pathlib import Path

import addon_runtime
import model_pack
import yaml

HERE = Path(__file__).resolve().parent
BASE = HERE.parents[1] / "faceid-addon"
RUNTIME = ("addon_runtime", "independent", "candidate", "entry", "intel_identity", "gallery_audit")
FACENOX_LICENSE = "9df8ad985dda74cabb315efa976f22434aa0c4bae153b93050649ccc805b20a0"


def _replace(data, before, after):
    if data.count(before) != 1:
        raise ValueError("Base image changed, check the preview recipe")
    return data.replace(before, after)


def _app_files():
    files = {}
    for sub in ("app", "static", "translations"):
        for p in sorted((BASE / sub).rglob("*")):
            if p.is_dir() or "__pycache__" in p.parts:
                continue
            if p.suffix not in {".py", ".js", ".css", ".html", ".woff", ".woff2", ".txt", ".yaml", ".svg"}:
                raise ValueError(f"Unexpected add-on file: {p.name}")
            name = p.relative_to(BASE).as_posix()
            data = model_pack._read(p)
            expected = model_pack._read(BASE.parent / name) if sub == "app" else data
            if name == "app/__init__.py":
                expected = expected.replace(b"ENTRY8 = False", b"ENTRY8 = True").replace(b"ENTRY8_DOOR = False", b"ENTRY8_DOOR = True")
            if data.replace(b"\r\n", b"\n") != expected.replace(b"\r\n", b"\n"):
                raise ValueError(f"Add-on mirror differs: {name}")
            files[name] = data
    return files


def build(models, destination, *, private_door=False):
    allowed, docs = model_pack._inventory()
    allowed = {**allowed, "liveness.onnx": addon_runtime.PAD_SHA256}
    license_text = model_pack._read(HERE / "Facenox-LICENSE.txt").replace(b"\r\n", b"\n")
    if hashlib.sha256(license_text).hexdigest() != FACENOX_LICENSE:
        raise ValueError("Unexpected Facenox license")
    files = {}
    for name, digest in allowed.items():
        data = model_pack._read(models / name)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Unexpected artifact: {name}")
        files["models/" + name] = data
    files.update(_app_files())
    for name in RUNTIME:
        files[name + ".py"] = model_pack._read(HERE / (name + ".py"))
    for name in ("LICENSE", "requirements.txt", ".dockerignore"):
        files[name] = model_pack._read(BASE / name)
    files["licenses/UI-LICENSES.txt"] = model_pack._read(HERE / "UI-LICENSES.txt")
    files["licenses/Facenox-LICENSE.txt"] = license_text
    files["licenses/InsightFace-MIT.txt"] = model_pack._read(HERE / "InsightFace-MIT.txt")
    for name, data in docs.items():
        if name != "manifest.sha256":
            files["licenses/" + name] = data
    # Paths in the add-on differ from the standalone five-file model archive.
    files["licenses/manifest.sha256"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n"
        for name, data in sorted(files.items()) if name.startswith(("models/", "licenses/")) or name == "LICENSE"
    ).encode()
    init = "app/__init__.py"
    diag = "app/diagnostic_mode.py"
    version = "8.0.1" if private_door else "8.0.0"
    if not all(value in files[init] for value in (b'VERSION = "8.0.1"', b"ENTRY8 = True", b"ENTRY8_DOOR = True")):
        raise ValueError("Expected the Entry 8 door build")
    if not private_door:
        files[init] = _replace(_replace(files[init], b'VERSION = "8.0.1"', b'VERSION = "8.0.0"'),
                               b"ENTRY8_DOOR = True", b"ENTRY8_DOOR = False")
        files["static/index.html"] = _replace(files["static/index.html"], b"UI_VERSION='8.0.1'", b"UI_VERSION='8.0.0'")
        for key in (b"DIAGNOSTIC_ONLY", b"OPENVINO_TEST_BUILD"):
            files[diag] = _replace(files[diag], key + b" = False", key + b" = True")
    config = yaml.safe_load(model_pack._read(BASE / "config.yaml"))
    config.update(name="FaceID 8 Preview", slug="faceid_entry8", version=version,
                  description="Private diagnostic build with Facenox liveness. No door output.",
                  ingress_entry=f"ui-{version}", panel_title="FaceID 8 Preview", arch=["amd64"], boot="manual")
    if private_door:
        config.update(name="FaceID 8 Private Door", slug="faceid_door8", panel_title="FaceID 8",
                      description="Private Access1 candidate. Requires independent enrollment audit and exclusive operation.")
    else:
        for name in ("map", "ports", "ports_description", "hassio_api", "services"):
            config.pop(name, None)
    files["config.yaml"] = yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode()
    build_from = yaml.safe_load(model_pack._read(BASE / "build.yaml"))["build_from"]
    files["build.yaml"] = yaml.safe_dump({"build_from": {"amd64": build_from["amd64"]}}).encode()

    docker = (BASE / "Dockerfile").read_text(encoding="utf8")
    start = docker.index("COPY licenses/ licenses/")
    end = docker.index("COPY requirements.txt .", start)
    docker = docker[:start] + "COPY models/ models/\nCOPY licenses/ licenses/\nCOPY LICENSE .\n" + docker[end:]
    if any(s in docker for s in ("buffalo", ".onnx", "curl -fL")):
        raise ValueError("Unexpected weight download")
    files["Dockerfile"] = docker.encode()
    run = (BASE / "run.sh").read_text(encoding="utf8")
    if not private_door:
        run = run[:run.index("MQTT_HOST=")] + """MQTT_HOST=''
MQTT_PORT=''
MQTT_USER=''
MQTT_PASSWORD=''
test -f /opt/faceid/models/liveness.onnx && test ! -L /opt/faceid/models/liveness.onnx || exit 1
""" + run[run.index("CAMERAS=$(", run.index("MQTT_HOST=")):]
        run = run.replace("test -f /data/faceid8-door/migration-report.json || exit 1\n", "")
        run = run.replace("test -f /data/faceid8-door/identity-space || exit 1\n", "")
        run = run.replace("/data/faceid8-door", "/data/faceid8")
    files["run.sh"] = run.encode()
    with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(files.items()):
            entry = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            entry.external_attr = (0o100755 if name == "run.sh" else 0o100644) << 16
            archive.writestr(entry, data, zipfile.ZIP_DEFLATED)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--commercial", action="store_true")
    cli.add_argument("--private-door", action="store_true", help="Separate manual Access1 candidate, never for redistribution")
    cli.add_argument("models", type=Path)
    cli.add_argument("destination", type=Path)
    args = cli.parse_args(argv)
    if args.commercial:
        cli.error(model_pack.HA_HOLD)
    build(args.models, args.destination, private_door=args.private_door)


if __name__ == "__main__":
    main()

"""Build only the allowlisted face models for the independent trial, never a full add-on."""

import argparse
import hashlib
import stat
import zipfile
from pathlib import Path

from candidate import EXPECTED as DETECTOR
from intel_identity import EXPECTED as IDENTITY

HERE = Path(__file__).resolve().parent
APACHE = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"
NOTICE = "08bf3b24ab355e7a28739451f4b3fc0b21be7e1eff292a2bdb9397eda9912c04"
HA_HOLD = (
    "Commercial HA release BLOCKED. Preview is diagnostics only. "
    "Facenox PAD training provenance and final image "
    "dependency audit remain open. See MODEL_NOTICES.md."
)


def _read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or linked file: {path.name}")
    return path.read_bytes()


def _inventory():
    # Keep PAD outside this archive. Its absence at runtime must still prevent startup.
    allowed = {**DETECTOR, **IDENTITY}
    if set(allowed) != {"met-medium.onnx", "point.bin", "point.xml", "retail.bin", "retail.xml"}:
        raise ValueError("Model inventory changed, review the licenses first")
    # Compare to a trusted checkout, never trust the incoming archive's checksums.
    docs = {name: _read(HERE / name).replace(b"\r\n", b"\n")
            for name in ("Apache-2.0.txt", "MODEL_NOTICES.md", "NOTICE")}
    for name, digest in (("Apache-2.0.txt", APACHE), ("NOTICE", NOTICE)):
        if hashlib.sha256(docs[name]).hexdigest() != digest:
            raise ValueError(f"Unexpected artifact: {name}")
    if not all(digest.encode() in docs["MODEL_NOTICES.md"] for digest in allowed.values()):
        raise ValueError("Outdated model notices")
    hashes = {**allowed, **{name: hashlib.sha256(data).hexdigest() for name, data in docs.items()}}
    docs["manifest.sha256"] = "".join(
        f"{digest}  {name}\n" for name, digest in hashes.items()
    ).encode()
    return allowed, docs


def verify(path):
    """Verify trial files without extraction. This cannot approve a commercial build."""
    allowed, docs = _inventory()
    names = allowed.keys() | docs.keys()
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        if len(members) != len(names) or {m.orig_filename for m in members} != names:
            raise ValueError("Missing, extra or duplicate archive member")
        for member in members:
            name = member.filename
            if (stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG)
                    or member.external_attr & 0x10 or member.file_size > 4 * 1024 * 1024):
                raise ValueError(f"Invalid type or size: {name}")
            data = archive.read(member)
            if name in allowed:
                if hashlib.sha256(data).hexdigest() != allowed[name]:
                    raise ValueError(f"Unexpected model: {name}")
            elif data != docs[name]:
                raise ValueError(f"Unexpected document: {name}")


def build(source, destination):
    allowed, docs = _inventory()
    files = {}
    for name, digest in allowed.items():
        data = _read(source / name)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Unexpected artifact: {name}")
        files[name] = data
    with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in (files | docs).items():
            archive.writestr(name, data)
    verify(destination)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true", help="Check an existing trial archive only")
    parser.add_argument("source", type=Path, help="Model directory, or ZIP with --verify")
    parser.add_argument("destination", type=Path, nargs="?")
    args = parser.parse_args(argv)
    if args.verify != (args.destination is None):
        parser.error("Use MODEL_DIR OUTPUT.zip or --verify ARCHIVE.zip")
    print(HA_HOLD)
    try:
        if args.verify:
            verify(args.source)
        else:
            build(args.source, args.destination)
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"Trial archive failed: {exc}\n")
    print("Trial archive integrity verified. Five model files, three notices and one manifest.")


if __name__ == "__main__":
    main()

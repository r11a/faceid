"""CPU capacity available to this process, including Linux container limits."""
import os
import re
from pathlib import Path, PurePosixPath

_PROC_SELF = Path("/proc/self")
_DEFAULT_MOUNT = Path("/sys/fs/cgroup")


def _read(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _mount_path(value):
    # mountinfo escapes spaces, tabs, newlines and backslashes as octal.
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def _quota_directories():
    groups = {}
    for line in _read(_PROC_SELF / "cgroup").splitlines():
        fields = line.split(":", 2)
        if len(fields) == 3 and (not fields[1] or "cpu" in fields[1].split(",")):
            group = PurePosixPath(fields[2])
            if group.is_absolute() and ".." not in group.parts:
                groups["cgroup" if fields[1] else "cgroup2"] = group
    for line in _read(_PROC_SELF / "mountinfo").splitlines():
        location, _, info = line.partition(" - ")
        fields, mount = location.split(), info.split()
        if len(fields) < 5 or len(mount) < 3 or mount[0] not in groups:
            continue
        if mount[0] == "cgroup" and "cpu" not in mount[2].split(","):
            continue
        root = PurePosixPath(_mount_path(fields[3]))
        directory = Path(_mount_path(fields[4]))
        group = groups[mount[0]]
        # A cgroup namespace may report paths relative to its delegated mount.
        relative = group.relative_to(root) if group.is_relative_to(root) else group.relative_to("/")
        current = directory.joinpath(*relative.parts)
        while True:
            yield current, mount[0]
            if current == directory:
                break
            current = current.parent
    # Conventional mounts also cover restricted containers without readable proc metadata.
    yield _DEFAULT_MOUNT, "cgroup2"
    yield _DEFAULT_MOUNT / "cpu", "cgroup"
    yield _DEFAULT_MOUNT / "cpu,cpuacct", "cgroup"


def cpu_budget() -> int:
    """Effective whole CPUs, conservatively rounding a fractional quota down."""
    limits = [os.cpu_count() or 1]
    try:
        affinity = os.sched_getaffinity(0)
        if affinity:
            limits.append(len(affinity))
    except (AttributeError, OSError):
        pass
    for directory, kind in set(_quota_directories()):
        try:
            if kind == "cgroup2":
                quota, period = map(int, _read(directory / "cpu.max").split())
            else:
                quota = int(_read(directory / "cpu.cfs_quota_us"))
                period = int(_read(directory / "cpu.cfs_period_us"))
        except ValueError:
            continue
        if quota > 0 and period > 0:
            limits.append(max(1, quota // period))
    return max(1, min(limits))


def auto_cpu_threads(budget: int) -> int:
    """Choose an inference thread count that leaves room for decoding and other services."""
    return max(1, min(8, budget // 2))

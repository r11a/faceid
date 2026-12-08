import pytest

from app import hardware


def configure(tmp_path, monkeypatch, group, fstype, root="/"):
    mount = tmp_path / "mount"
    mount.mkdir()
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "cgroup").write_text(group)
    (proc / "mountinfo").write_text(
        f"20 1 0:23 {root} {mount.as_posix()} rw - {fstype} cgroup rw,cpu,cpuacct\n")
    monkeypatch.setattr(hardware, "_PROC_SELF", proc)
    monkeypatch.setattr(hardware, "_DEFAULT_MOUNT", tmp_path / "unmounted")
    monkeypatch.setattr(hardware.os, "cpu_count", lambda: 24)
    monkeypatch.setattr(hardware.os, "sched_getaffinity", lambda pid: set(range(12)), raising=False)
    return mount


def test_v2_uses_lowest_visible_ancestor_quota(tmp_path, monkeypatch):
    mount = configure(tmp_path, monkeypatch, "0::/tenant/service/work\n", "cgroup2", "/tenant")
    leaf = mount / "service" / "work"
    leaf.mkdir(parents=True)
    (mount / "cpu.max").write_text("900000 100000")
    (leaf.parent / "cpu.max").write_text("350000 100000")
    (leaf / "cpu.max").write_text("max 100000")
    assert hardware.cpu_budget() == 3


def test_v1_namespace_root_and_fractional_quota(tmp_path, monkeypatch):
    mount = configure(tmp_path, monkeypatch, "3:cpuacct,cpu:/\n", "cgroup", "/docker/abcdef")
    (mount / "cpu.cfs_period_us").write_text("100000")
    (mount / "cpu.cfs_quota_us").write_text("25000")
    assert hardware.cpu_budget() == 1
    (mount / "cpu.cfs_quota_us").write_text("-1")
    assert hardware.cpu_budget() == 12


@pytest.mark.parametrize(("budget", "threads"), [(1, 1), (3, 1), (4, 2), (16, 8), (128, 8)])
def test_automatic_threads_reserve_capacity(budget, threads):
    assert hardware.auto_cpu_threads(budget) == threads

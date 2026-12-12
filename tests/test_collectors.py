from __future__ import annotations

import pathlib
from types import SimpleNamespace

from sextant_agent import collectors


def _patch_mounts(monkeypatch, mounts_text: str, devices: dict[str, int], usage: dict[str, tuple[int, int]]):
    """Patch /proc/mounts, os.stat and os.statvfs for _linux_disks tests.

    ``devices`` maps a path to its st_dev; ``usage`` maps a mount point to
    (total_bytes, free_bytes).
    """
    real_read_text = pathlib.Path.read_text

    def fake_read_text(path, *args, **kwargs):
        if str(path) == "/proc/mounts":
            return mounts_text
        return real_read_text(path, *args, **kwargs)

    def fake_stat(path, *args, **kwargs):
        if str(path) in devices:
            return SimpleNamespace(st_dev=devices[str(path)])
        raise OSError("no such path")

    def fake_statvfs(path, *args, **kwargs):
        key = str(path)
        if key in usage:
            total, free = usage[key]
            frsize = 4096
            return SimpleNamespace(
                f_blocks=total // frsize,
                f_bavail=free // frsize,
                f_frsize=frsize,
            )
        raise OSError("no such mount")

    monkeypatch.setattr(pathlib.Path, "read_text", fake_read_text)
    monkeypatch.setattr(collectors.os, "stat", fake_stat)
    monkeypatch.setattr(collectors.os, "statvfs", fake_statvfs)


def test_linux_disks_skips_overlay_mirroring_a_real_mount(monkeypatch):
    mounts = (
        "proc /proc proc rw 0 0\n"
        "/dev/sda1 / ext4 rw 0 0\n"
        "overlay /var/lib/docker/overlay2/aaa/merged overlay rw,lowerdir=/var/lib/docker/overlay2/aaa/lower,upperdir=/var/lib/docker/overlay2/aaa/upper,workdir=/var/lib/docker/overlay2/aaa/work 0 0\n"
        "overlay /var/lib/docker/overlay2/bbb/merged overlay rw,lowerdir=/var/lib/docker/overlay2/bbb/lower,upperdir=/var/lib/docker/overlay2/bbb/upper,workdir=/var/lib/docker/overlay2/bbb/work 0 0\n"
    )
    _patch_mounts(
        monkeypatch,
        mounts,
        devices={
            "/": 100,
            "/var/lib/docker/overlay2/aaa/merged": 200,
            "/var/lib/docker/overlay2/bbb/merged": 300,
            "/var/lib/docker/overlay2/aaa/upper": 100,
            "/var/lib/docker/overlay2/aaa/lower": 100,
            "/var/lib/docker/overlay2/aaa/work": 100,
            "/var/lib/docker/overlay2/bbb/upper": 100,
            "/var/lib/docker/overlay2/bbb/lower": 100,
            "/var/lib/docker/overlay2/bbb/work": 100,
        },
        usage={
            "/": (100 * 1024 * 1024, 20 * 1024 * 1024),
            "/var/lib/docker/overlay2/aaa/merged": (100 * 1024 * 1024, 20 * 1024 * 1024),
            "/var/lib/docker/overlay2/bbb/merged": (100 * 1024 * 1024, 20 * 1024 * 1024),
        },
    )
    disks = collectors._linux_disks()
    # The overlays mirror /, so only / is reported; no duplicate disk alerts.
    assert [disk["mount"] for disk in disks] == ["/"]
    assert disks[0]["percent"] == 80.0


def test_linux_disks_keeps_overlay_on_a_dedicated_filesystem(monkeypatch):
    mounts = (
        "proc /proc proc rw 0 0\n"
        "/dev/sda1 / ext4 rw 0 0\n"
        "/dev/sdb1 /data ext4 rw 0 0\n"
        "overlay /srv/overlay/merged overlay rw,upperdir=/srv/overlay/upper,workdir=/srv/overlay/work,lowerdir=/srv/overlay/lower 0 0\n"
    )
    _patch_mounts(
        monkeypatch,
        mounts,
        devices={
            "/": 100,
            "/data": 500,
            "/srv/overlay/merged": 500,
            "/srv/overlay/upper": 500,
            "/srv/overlay/lower": 500,
            "/srv/overlay/work": 500,
        },
        usage={
            "/": (100 * 1024 * 1024, 50 * 1024 * 1024),
            "/data": (200 * 1024 * 1024, 100 * 1024 * 1024),
            "/srv/overlay/merged": (200 * 1024 * 1024, 100 * 1024 * 1024),
        },
    )
    disks = collectors._linux_disks()
    # The overlay lives on /data's device but /data is already reported; the
    # overlay mirrors the same filesystem and is skipped.
    assert [disk["mount"] for disk in disks] == ["/", "/data"]


def test_linux_disks_dedupes_overlays_sharing_backing_devices(monkeypatch):
    mounts = (
        "proc /proc proc rw 0 0\n"
        "/dev/sda1 / ext4 rw 0 0\n"
        "overlay /mnt/docker-a/merged overlay rw,upperdir=/mnt/docker-a/upper,workdir=/mnt/docker-a/work,lowerdir=/mnt/docker-a/lower 0 0\n"
        "overlay /mnt/docker-b/merged overlay rw,upperdir=/mnt/docker-b/upper,workdir=/mnt/docker-b/work,lowerdir=/mnt/docker-b/lower 0 0\n"
    )
    # Both overlays and their backing dirs live on the same dedicated device
    # that is not otherwise mounted.
    _patch_mounts(
        monkeypatch,
        mounts,
        devices={
            "/": 100,
            "/mnt/docker-a/merged": 700,
            "/mnt/docker-b/merged": 700,
            "/mnt/docker-a/upper": 700,
            "/mnt/docker-a/lower": 700,
            "/mnt/docker-a/work": 700,
            "/mnt/docker-b/upper": 700,
            "/mnt/docker-b/lower": 700,
            "/mnt/docker-b/work": 700,
        },
        usage={
            "/": (100 * 1024 * 1024, 50 * 1024 * 1024),
            "/mnt/docker-a/merged": (50 * 1024 * 1024, 10 * 1024 * 1024),
            "/mnt/docker-b/merged": (50 * 1024 * 1024, 10 * 1024 * 1024),
        },
    )
    disks = collectors._linux_disks()
    # Two overlays on the same backing device collapse into one entry.
    assert [disk["mount"] for disk in disks] == ["/", "/mnt/docker-a/merged"]


def test_linux_disks_skips_pseudo_filesystems(monkeypatch):
    mounts = (
        "proc /proc proc rw 0 0\n"
        "sysfs /sys sysfs rw 0 0\n"
        "tmpfs /dev/shm tmpfs rw 0 0\n"
        "/dev/sda1 / ext4 rw 0 0\n"
    )
    _patch_mounts(
        monkeypatch,
        mounts,
        devices={"/": 100},
        usage={"/": (100 * 1024 * 1024, 50 * 1024 * 1024)},
    )
    disks = collectors._linux_disks()
    assert [disk["mount"] for disk in disks] == ["/"]
# Copyright 2026 Saeed Nourian
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""
Tests for loop device attach and read-only mount.
"""

import ctypes
import errno
import os
import shutil
import struct
import subprocess
import types

import pytest

from kerf import loopdev

needs_root = pytest.mark.skipif(
    os.geteuid() != 0 or not os.path.exists("/dev/loop-control"),
    reason="needs root and /dev/loop-control")
needs_mkfs = pytest.mark.skipif(
    shutil.which("mkfs.ext4") is None, reason="mkfs.ext4 missing")


def _blob(tmp_path, offset, magic):
    data = bytearray(0x20000)
    data[offset:offset + len(magic)] = magic
    path = tmp_path / "img"
    path.write_bytes(bytes(data))
    return str(path)


def test_loop_info64_matches_the_kernel_struct_size():
    assert loopdev.LOOP_INFO64.size == 232


@pytest.mark.parametrize("offset, magic, fstype", [
    (1080, b"\x53\xef", "ext4"),
    (0, b"XFSB", "xfs"),
    (0x10040, b"_BHRfS_M", "btrfs"),
])
def test_filesystem_is_known_by_its_superblock_magic(tmp_path, offset, magic, fstype):
    assert loopdev.probe_fstype(_blob(tmp_path, offset, magic)) == fstype


def test_data_without_a_superblock_is_not_a_filesystem(tmp_path):
    assert loopdev.probe_fstype(_blob(tmp_path, 0, b"")) is None


@pytest.fixture(name="ext4_image")
def _ext4_image(tmp_path):
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    (root / "etc" / "os-release").write_text("ID=test\n")
    img = tmp_path / "disk.raw"
    subprocess.run(["mkfs.ext4", "-q", "-d", str(root), str(img), "16M"], check=True)
    return str(img)


@needs_root
@needs_mkfs
def test_root_of_a_whole_disk_image_is_mounted_read_only(ext4_image):
    with loopdev.mount_image(ext4_image) as image:
        with open(os.path.join(image.root, "etc/os-release"), encoding="utf-8") as f:
            assert f.read() == "ID=test\n"
        with pytest.raises(OSError):
            os.mkdir(os.path.join(image.root, "new"))
    assert not os.path.exists(image.root)


@needs_root
@needs_mkfs
def test_another_device_of_the_image_can_be_mounted(ext4_image):
    with loopdev.mount_image(ext4_image) as image:
        with loopdev.mount_device(image.loop.path) as mnt:
            assert os.path.isdir(os.path.join(mnt, "etc"))


@needs_root
@needs_mkfs
def test_a_missing_partition_is_rejected(ext4_image):
    with pytest.raises(loopdev.LoopMountError, match="no partition 2"):
        with loopdev.mount_image(ext4_image, partition=2):
            pass


def _mbr_image(tmp_path, ext4_image):
    """A disk with an empty first partition and the ext4 filesystem as the second."""
    with open(ext4_image, "rb") as f:
        fs = f.read()
    start1, size1 = 2048, 2048
    start2, size2 = start1 + size1, len(fs) // 512
    mbr = bytearray(512)
    for slot, (start, size) in enumerate([(start1, size1), (start2, size2)]):
        entry = 446 + 16 * slot
        mbr[entry + 4] = 0x83
        mbr[entry + 8:entry + 16] = struct.pack("<II", start, size)
    mbr[510:512] = b"\x55\xaa"
    path = tmp_path / "mbr.raw"
    with open(path, "wb") as f:
        f.write(mbr)
        f.seek(start2 * 512)
        f.write(fs)
    return str(path)


@needs_root
@needs_mkfs
def test_partitioned_image_picks_the_largest_partition_with_etc(ext4_image, tmp_path):
    image = _mbr_image(tmp_path, ext4_image)
    with loopdev.mount_image(image) as mounted:
        assert mounted.root_dev.endswith("p2")
        assert sorted(mounted.loop.partitions()) == [1, 2]
        assert os.path.isdir(os.path.join(mounted.root, "etc"))


@needs_root
@needs_mkfs
def test_partition_number_selects_a_partition(ext4_image, tmp_path):
    image = _mbr_image(tmp_path, ext4_image)
    with loopdev.mount_image(image, partition=2) as mounted:
        assert mounted.root_dev.endswith("p2")
    with pytest.raises(loopdev.LoopMountError, match="Unsupported filesystem"):
        with loopdev.mount_image(image, partition=1):
            pass


def _fake_libc(monkeypatch, umount_results=()):
    """Replace libc: mount() succeeds, umount2() returns the given results in turn."""
    calls = {"mount": [], "umount2": []}
    results = list(umount_results)

    def mount(*args):
        calls["mount"].append(args)
        return 0

    def umount2(_target, flags):
        calls["umount2"].append(flags)
        ctypes.set_errno(errno.EBUSY)
        return results.pop(0) if results else 0

    monkeypatch.setattr(loopdev, "_get_libc",
                        lambda: types.SimpleNamespace(mount=mount, umount2=umount2))
    return calls


def test_xfs_is_mounted_without_replay_and_without_the_uuid_check(monkeypatch):
    calls = _fake_libc(monkeypatch)
    loopdev.mount_readonly("/dev/x", "/mnt/x", "xfs")
    assert calls["mount"][0][-1] == b"norecovery,nouuid"


def test_busy_mount_is_detached_lazily(monkeypatch):
    calls = _fake_libc(monkeypatch, umount_results=[-1, 0])
    with loopdev.mount_device("/dev/x", "ext4"):
        pass
    assert calls["umount2"] == [0, loopdev.MNT_DETACH]


def test_missing_backing_file_is_a_loop_mount_error(tmp_path):
    with pytest.raises(loopdev.LoopMountError, match="Cannot open"):
        with loopdev.LoopDevice(str(tmp_path / "missing.raw")):
            pass


def test_error_in_the_body_is_not_replaced(monkeypatch):
    _fake_libc(monkeypatch, umount_results=[-1, 0])  # busy, then detached
    with pytest.raises(RuntimeError, match="boom"):
        with loopdev.mount_device("/dev/x", "ext4"):
            raise RuntimeError("boom")

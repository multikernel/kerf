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

import os
import shutil
import subprocess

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

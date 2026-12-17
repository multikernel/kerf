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
Tests for the root filesystem and kernel of a qcow2 image.
"""

# pylint: disable=redefined-outer-name
import contextlib
import os
import types
from pathlib import Path

import pytest

from kerf import vmimage
from kerf.daxfs import DaxfsError
from kerf.qcow2 import Qcow2Error


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    """Replace the steps that need root with ones that log what they see."""
    log = []
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    work = tmp_path / "work"
    monkeypatch.setattr(vmimage, "WORK_DIR", str(work))

    def fake_convert(source, dest):
        log.append(("convert", source))
        Path(dest).write_bytes(b"raw")
        return 3

    @contextlib.contextmanager
    def fake_mount(raw):
        log.append(("mount", os.path.exists(raw)))
        try:
            yield types.SimpleNamespace(root=str(root), root_dev="/dev/p1", loop=None)
        finally:
            log.append(("umount", os.path.exists(raw)))

    def fake_create(rootfs, name):
        log.append(("daxfs", rootfs, name))
        return "daxfs-image"

    monkeypatch.setattr(vmimage, "convert_to_raw", fake_convert)
    monkeypatch.setattr(vmimage, "mount_image", fake_mount)
    monkeypatch.setattr(vmimage, "create_daxfs_image", fake_create)
    return types.SimpleNamespace(log=log, root=root, work=work)


def steps(pipeline):
    return [entry[0] for entry in pipeline.log]


def test_rootfs_is_built_while_the_image_is_mounted(pipeline):
    result = vmimage.rootfs_from_qcow2("/img/vm.qcow2", "vm1", want_kernel=False)
    assert result.daxfs == "daxfs-image"
    assert result.kernel_fd == -1
    assert steps(pipeline) == ["convert", "mount", "daxfs", "umount"]
    assert pipeline.log[0] == ("convert", "/img/vm.qcow2")
    assert pipeline.log[1] == ("mount", True)
    assert pipeline.log[2][1:3] == (str(pipeline.root), "vm1")
    assert pipeline.log[3] == ("umount", True)
    assert not list(pipeline.work.iterdir())


def test_kernel_is_opened_before_the_image_is_unmounted(pipeline, monkeypatch):
    def fake_open(image):
        pipeline.log.append(("kernel", image.root))
        return os.open(os.devnull, os.O_RDONLY), "boot/vmlinuz-6.1.0-1"

    monkeypatch.setattr(vmimage, "open_kernel", fake_open)
    result = vmimage.rootfs_from_qcow2("/img/vm.qcow2", "vm1", want_kernel=True)
    try:
        assert result.kernel_name == "boot/vmlinuz-6.1.0-1"
        assert result.kernel_fd >= 0
        assert steps(pipeline) == ["convert", "mount", "kernel", "daxfs", "umount"]
    finally:
        os.close(result.kernel_fd)


def test_kernel_descriptor_is_closed_when_the_rootfs_cannot_be_built(pipeline, monkeypatch):
    opened = []

    def fake_open(_image):
        fd = os.open(os.devnull, os.O_RDONLY)
        opened.append(fd)
        return fd, "vmlinuz-6.1.0-1"

    def broken(*_args, **_kwargs):
        raise DaxfsError("no room in the pool")

    monkeypatch.setattr(vmimage, "open_kernel", fake_open)
    monkeypatch.setattr(vmimage, "create_daxfs_image", broken)
    with pytest.raises(DaxfsError):
        vmimage.rootfs_from_qcow2("/img/vm.qcow2", "vm1", want_kernel=True)
    with pytest.raises(OSError):
        os.fstat(opened[0])
    assert pipeline.log[-1] == ("umount", True)
    assert not list(pipeline.work.iterdir())


def test_failed_decode_leaves_nothing_behind(pipeline, monkeypatch):
    def broken(_source, dest):
        Path(dest).write_bytes(b"partial")
        raise Qcow2Error("not a qcow2 image (bad magic)")

    monkeypatch.setattr(vmimage, "convert_to_raw", broken)
    with pytest.raises(Qcow2Error):
        vmimage.rootfs_from_qcow2("/img/vm.qcow2", "vm1", want_kernel=False)
    assert not pipeline.log
    assert not list(pipeline.work.iterdir())

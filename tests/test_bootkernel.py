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
Tests for locating the kernel of a VM image.
"""

import contextlib
import glob
import os
import types

import pytest

from kerf import bootkernel, vmlinuz
from kerf.bootkernel import BootKernelError, find_kernel, kernel_version
from kerf.loopdev import LoopMountError
from kerf.vmlinuz import VmlinuzError

needs_memfd = pytest.mark.skipif(
    not hasattr(os, "memfd_create"), reason="os.memfd_create missing")

ROOT = bootkernel.ROOT_LAYOUTS
BOOT = bootkernel.BOOT_LAYOUTS


def touch(root, *names, data=b"kernel image"):
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def test_versions_compare_as_numbers():
    assert kernel_version("6.8.0-147-generic") > kernel_version("6.8.0-9-generic")
    assert kernel_version("6.10.0") > kernel_version("6.9.0")
    assert kernel_version("5.14.0-741.22.1.el9_9.x86_64") is not None
    assert kernel_version("6.1.0-58-cloud-amd64") is not None


@pytest.mark.parametrize("release", [
    "", "old", "0-rescue-5591b702152f4c43b5731ef2c090d585",
    "6.8.0-147-generic.hmac", "6.8.0-147-generic.old", "generic",
])
def test_what_is_not_an_installed_kernel_has_no_version(release):
    assert kernel_version(release) is None


def test_fedora_layout_keeps_the_kernel_under_lib_modules(tmp_path):
    touch(tmp_path, "lib/modules/5.14.0-1.el9/vmlinuz", "lib/modules/5.14.0-10.el9/vmlinuz")
    found = find_kernel(str(tmp_path), ROOT)
    assert found == str(tmp_path / "lib/modules/5.14.0-10.el9/vmlinuz")


def test_debian_layout_picks_the_highest_kernel_in_boot(tmp_path):
    touch(tmp_path, "boot/vmlinuz-6.1.0-9-cloud-amd64", "boot/vmlinuz-6.1.0-58-cloud-amd64",
          "boot/initrd.img-6.1.0-58-cloud-amd64")
    found = find_kernel(str(tmp_path), ROOT)
    assert found == str(tmp_path / "boot/vmlinuz-6.1.0-58-cloud-amd64")


def test_lib_modules_is_searched_before_boot(tmp_path):
    touch(tmp_path, "lib/modules/5.14.0-1/vmlinuz", "boot/vmlinuz-6.1.0-1")
    assert find_kernel(str(tmp_path), ROOT).endswith("lib/modules/5.14.0-1/vmlinuz")


def test_boot_partition_has_the_kernel_at_its_top_level(tmp_path):
    touch(tmp_path, "vmlinuz", "vmlinuz.old", "vmlinuz-6.8.0-147-generic",
          "vmlinuz-0-rescue-5591b702", ".vmlinuz-6.9.0.hmac")
    assert find_kernel(str(tmp_path), BOOT) == str(tmp_path / "vmlinuz-6.8.0-147-generic")


def test_boot_partition_may_hold_a_whole_tree(tmp_path):
    touch(tmp_path, "boot/vmlinuz-6.8.0-1")
    assert find_kernel(str(tmp_path), BOOT) == str(tmp_path / "boot/vmlinuz-6.8.0-1")


def test_unversioned_files_are_not_kernels(tmp_path):
    touch(tmp_path, "boot/vmlinuz", "boot/vmlinuz.old", "boot/vmlinuz-0-rescue-1")
    assert find_kernel(str(tmp_path), ROOT) is None


def test_symlink_out_of_the_image_is_ignored(tmp_path):
    root = tmp_path / "root"
    (root / "boot").mkdir(parents=True)
    outside = touch(tmp_path, "host-kernel") / "host-kernel"
    os.symlink(outside, root / "boot/vmlinuz-6.1.0-1")
    assert find_kernel(str(root), ROOT) is None


def test_symlink_inside_the_image_is_followed(tmp_path):
    touch(tmp_path, "usr/lib/kernel")
    (tmp_path / "boot").mkdir()
    os.symlink("../usr/lib/kernel", tmp_path / "boot/vmlinuz-6.1.0-1")
    assert find_kernel(str(tmp_path), ROOT) is not None


def _image(root, partitions, root_dev="/dev/p1"):
    loop = types.SimpleNamespace(partitions=lambda: partitions)
    return types.SimpleNamespace(root=str(root), root_dev=root_dev, loop=loop)


def _mounts(monkeypatch, trees):
    """Fake mount_device: a device maps to a directory, or to an error."""
    log = []

    @contextlib.contextmanager
    def fake(dev):
        if trees[dev] is None:
            raise LoopMountError(f"Unsupported filesystem on {dev}")
        log.append(("mount", dev))
        try:
            yield str(trees[dev])
        finally:
            log.append(("umount", dev))

    monkeypatch.setattr(bootkernel, "mount_device", fake)
    return log


@needs_memfd
def test_kernel_of_the_root_is_found_without_mounting_anything(monkeypatch, tmp_path):
    root = touch(tmp_path / "root", "lib/modules/5.14.0-1/vmlinuz", data=b"rocky")
    log = _mounts(monkeypatch, {})
    fd, name = bootkernel.open_kernel(_image(root, {1: "/dev/p1", 2: "/dev/p2"}))
    try:
        assert name == "lib/modules/5.14.0-1/vmlinuz"
        assert os.pread(fd, 100, 0) == b"rocky"
    finally:
        os.close(fd)
    assert not log


@needs_memfd
def test_kernel_is_in_memory_so_that_the_mount_can_go(monkeypatch, tmp_path):
    root = touch(tmp_path / "root", "boot/vmlinuz-6.1.0-1")
    _mounts(monkeypatch, {})
    fd, _ = bootkernel.open_kernel(_image(root, {}))
    try:
        assert os.readlink(f"/proc/self/fd/{fd}").startswith("/memfd:")
    finally:
        os.close(fd)


@needs_memfd
def test_other_partitions_are_searched_in_order(monkeypatch, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    efi = touch(tmp_path / "efi", "EFI/BOOT/bootx64.efi")
    boot = touch(tmp_path / "boot", "vmlinuz-6.8.0-147-generic", "vmlinuz", data=b"ubuntu")
    log = _mounts(monkeypatch, {"/dev/p14": None, "/dev/p15": efi, "/dev/p16": boot})
    image = _image(root, {1: "/dev/p1", 14: "/dev/p14", 15: "/dev/p15", 16: "/dev/p16"})
    fd, name = bootkernel.open_kernel(image)
    try:
        assert name == "vmlinuz-6.8.0-147-generic"
        assert os.pread(fd, 100, 0) == b"ubuntu"
    finally:
        os.close(fd)
    assert log == [("mount", "/dev/p15"), ("umount", "/dev/p15"),
                   ("mount", "/dev/p16"), ("umount", "/dev/p16")]


def test_image_without_a_kernel_is_rejected(monkeypatch, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    data = touch(tmp_path / "data", "somefile")
    log = _mounts(monkeypatch, {"/dev/p2": data, "/dev/p3": None})
    image = _image(root, {1: "/dev/p1", 2: "/dev/p2", 3: "/dev/p3"})
    with pytest.raises(BootKernelError, match="No kernel"):
        bootkernel.open_kernel(image)
    assert log == [("mount", "/dev/p2"), ("umount", "/dev/p2")]


@needs_memfd
def test_copy_survives_short_writes(monkeypatch, tmp_path):
    path = touch(tmp_path, "k", data=b"0123456789" * 100) / "k"
    real_write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real_write(fd, bytes(data[:7])))
    src = os.open(path, os.O_RDONLY)
    try:
        memfd = vmlinuz.copy_to_memfd(src, 1 << 20)
    finally:
        os.close(src)
    try:
        assert os.pread(memfd, 2000, 0) == b"0123456789" * 100
    finally:
        os.close(memfd)


@needs_memfd
def test_failed_copy_is_a_boot_kernel_error_and_leaks_no_fd(monkeypatch, tmp_path):
    path = touch(tmp_path, "k") / "k"
    src = os.open(path, os.O_RDONLY)

    def broken(*_args):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(os, "pread", broken)
    before = len(os.listdir("/proc/self/fd"))
    try:
        with pytest.raises(VmlinuzError, match="Cannot read the kernel"):
            vmlinuz.copy_to_memfd(src, 1 << 20)
    finally:
        os.close(src)
    assert len(os.listdir("/proc/self/fd")) == before - 1


def test_equal_versions_resolve_the_same_way_whatever_the_glob_order(monkeypatch, tmp_path):
    touch(tmp_path, "boot/vmlinuz-6.8.0-1-lowlatency", "boot/vmlinuz-6.8.0-1-generic")
    real_glob = glob.glob
    for order in (lambda found: found, lambda found: found[::-1]):
        monkeypatch.setattr(
            bootkernel.glob, "glob", lambda pattern, order=order: order(real_glob(pattern)))
        assert find_kernel(str(tmp_path), ROOT) == str(tmp_path / "boot/vmlinuz-6.8.0-1-generic")


@needs_memfd
def test_kernel_over_the_size_limit_is_refused_before_it_is_copied(monkeypatch, tmp_path):
    root = touch(tmp_path / "root", "boot/vmlinuz-6.1.0-1", data=b"0123456789")
    monkeypatch.setattr(bootkernel, "MAX_KERNEL_SIZE", 4)
    with pytest.raises(BootKernelError, match="too large"):
        bootkernel.open_kernel(_image(root, {}))


@needs_memfd
def test_open_kernel_fd_copies_a_plain_kernel_only_when_asked_to(tmp_path):
    path = touch(tmp_path, "k", data=b"plain") / "k"
    fd = vmlinuz.open_kernel_fd(path, in_memory=True)
    try:
        assert os.readlink(f"/proc/self/fd/{fd}").startswith("/memfd:")
        assert os.pread(fd, 10, 0) == b"plain"
    finally:
        os.close(fd)
    fd = vmlinuz.open_kernel_fd(path)
    try:
        assert not os.readlink(f"/proc/self/fd/{fd}").startswith("/memfd:")
    finally:
        os.close(fd)

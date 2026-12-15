# Copyright 2026 Multikernel Technologies, Inc.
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

"""The rootfs kerf load builds for an instance: what replaces it, and what gives it back."""

import errno
import os

import pytest
from click.testing import CliRunner

import kerf.daxfs
from kerf.daxfs import DaxfsImage
from kerf.delete import main as delete_main
from kerf.load import main as load_main


@pytest.fixture(name="released")
def released_fixture(monkeypatch):
    calls = []
    monkeypatch.setattr(load_main, "release_rootfs", calls.append)
    return calls


@pytest.fixture(name="kernel")
def kernel_fixture(tmp_path, monkeypatch):
    path = tmp_path / "vmlinux"
    path.write_bytes(b"\x7fELF" + bytes(1020))
    monkeypatch.setattr(load_main, "resolve_instance", lambda name, id: ("vm1", 1))
    monkeypatch.setattr(load_main, "get_instance_status", lambda name: "ready")
    monkeypatch.setattr(load_main, "open_kernel_fd", lambda p: os.open(p, os.O_RDONLY))
    monkeypatch.setattr(load_main, "image_supports_lockdown", lambda fd: False)
    monkeypatch.setattr(load_main, "inspect_kernel_image", lambda p: {})
    monkeypatch.setattr(load_main, "save_instance_metadata", lambda i, m: None)
    monkeypatch.setattr(kerf.daxfs, "create_daxfs_image",
                        lambda path, name: DaxfsImage(phys_addr=0x1000, size=0x1000))
    return path


def run_load(kernel, *extra):
    args = ["vm1", f"--kernel={kernel}", *extra]
    return CliRunner().invoke(load_main.load, args)


def rootfs_args(tmp_path):
    return [f"--rootfs-dir={tmp_path}", "--entrypoint=/sbin/init"]


def test_failed_kexec_releases_the_daxfs(kernel, tmp_path, released, monkeypatch):
    def refuse(*args):
        raise OSError(errno.ENOEXEC, os.strerror(errno.ENOEXEC))
    monkeypatch.setattr(load_main, "load_image", refuse)

    result = run_load(kernel, *rootfs_args(tmp_path))

    assert result.exit_code == 1
    assert released == ["vm1"]


def test_unopenable_kernel_releases_the_daxfs(kernel, tmp_path, released, monkeypatch):
    def refuse(path):
        raise OSError(errno.EACCES, os.strerror(errno.EACCES))
    monkeypatch.setattr(load_main, "open_kernel_fd", refuse)

    result = run_load(kernel, *rootfs_args(tmp_path))

    assert result.exit_code == 3
    assert released == ["vm1"]


def test_failed_daxfs_creation_releases_what_it_left(kernel, tmp_path, released, monkeypatch):
    def refuse(path, name):
        raise kerf.daxfs.DaxfsError("out of pool memory")
    monkeypatch.setattr(kerf.daxfs, "create_daxfs_image", refuse)

    result = run_load(kernel, *rootfs_args(tmp_path))

    assert result.exit_code == 1
    assert released == ["vm1"]


def test_loaded_kernel_keeps_its_daxfs(kernel, tmp_path, released, monkeypatch):
    monkeypatch.setattr(load_main, "load_image",
                        lambda *args: os.open(os.devnull, os.O_RDONLY))

    result = run_load(kernel, *rootfs_args(tmp_path))

    assert result.exit_code == 0, result.output
    assert not released


def test_load_without_a_rootfs_releases_nothing(kernel, released, monkeypatch):
    def refuse(*args):
        raise OSError(errno.ENOEXEC, os.strerror(errno.ENOEXEC))
    monkeypatch.setattr(load_main, "load_image", refuse)

    result = run_load(kernel)

    assert result.exit_code == 1
    assert not released


@pytest.mark.parametrize("status", ["loaded", "active"])
def test_loaded_instance_keeps_its_rootfs(kernel, released, monkeypatch, status):
    built = []
    monkeypatch.setattr(load_main, "get_instance_status", lambda name: status)
    monkeypatch.setattr(kerf.daxfs, "create_daxfs_image",
                        lambda path, name: built.append(name))

    result = run_load(kernel, *rootfs_args(kernel.parent))

    assert result.exit_code == 1
    assert "kerf unload vm1" in result.output
    assert not built
    assert not released


def test_delete_releases_the_rootfs(monkeypatch):
    calls = []

    class Manager:
        def apply_removal_overlay(self, _name):
            return 3

    monkeypatch.setattr(delete_main, "resolve_instance", lambda name, id: ("vm1", 1))
    monkeypatch.setattr(delete_main, "get_instance_status", lambda name: "ready")
    monkeypatch.setattr(delete_main, "DeviceTreeManager", Manager)
    monkeypatch.setattr(delete_main.Vnet, "unroute", lambda self, name: None)
    monkeypatch.setattr(delete_main, "release_rootfs",
                        lambda name, verbose: calls.append(name))
    monkeypatch.setattr("kerf.metadata.delete_instance_metadata", lambda i: None)

    result = CliRunner().invoke(delete_main.delete, ["vm1"])

    assert result.exit_code == 0, result.output
    assert calls == ["vm1"]

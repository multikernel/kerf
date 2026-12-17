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
Tests for kerf load --qcow2.
"""

# pylint: disable=redefined-outer-name
import importlib
import os
import types

import pytest
from click.testing import CliRunner

from kerf import vmimage
from kerf.daxfs import KERF_INIT_PATH, DaxfsImage
from kerf.qcow2 import Qcow2Error

main = importlib.import_module("kerf.load.main")

KERNEL_NAME = "boot/vmlinuz-6.1.0-1"


def invoke(*args):
    return CliRunner().invoke(main.load, ["vm1", *args])


def test_kernel_is_required_without_a_qcow2_image():
    result = invoke()
    assert result.exit_code == 2
    assert "--kernel" in result.output


@pytest.mark.parametrize("other", [
    ["--image=nginx"],
    ["--rootfs-dir=/mnt/rootfs", "--entrypoint=/sbin/init"],
])
def test_qcow2_cannot_be_combined_with_another_rootfs(other):
    result = invoke("--qcow2=vm.qcow2", *other)
    assert result.exit_code == 2
    assert "--qcow2" in result.output


def test_entrypoint_alone_is_refused():
    result = invoke("--kernel=/boot/vmlinuz", "--entrypoint=/sbin/init")
    assert result.exit_code == 2
    assert "--qcow2" in result.output


@pytest.fixture
def system(monkeypatch, tmp_path):
    """Run kerf load with everything that touches the host replaced."""
    seen = {}
    image_kernel = tmp_path / "image-kernel"
    image_kernel.write_bytes(b"image kernel")
    qcow2 = tmp_path / "vm.qcow2"
    qcow2.write_bytes(b"")

    def rootfs_from_qcow2(path, name, want_kernel):
        seen["qcow2"] = (path, name, want_kernel)
        fd = os.open(image_kernel, os.O_RDONLY) if want_kernel else -1
        return vmimage.Qcow2Rootfs(
            daxfs=DaxfsImage(phys_addr=0x1000, size=4096),
            kernel_fd=fd,
            kernel_name=KERNEL_NAME if want_kernel else "",
        )

    def load_image(_instance_id, kernel_fd, _initrd_fd, cmdline, _flags):
        seen["kernel"] = os.pread(kernel_fd, 64, 0)
        seen["cmdline"] = cmdline
        return os.open(os.devnull, os.O_RDONLY)

    monkeypatch.setattr(main, "resolve_instance", lambda name, instance_id: ("vm1", 1))
    monkeypatch.setattr(main, "kexec_signatures_enforced", lambda: False)
    monkeypatch.setattr(main, "image_supports_lockdown", lambda fd: None)
    monkeypatch.setattr(main, "load_image", load_image)
    monkeypatch.setattr(main, "inspect_kernel_image", lambda path: {"path": str(path)})
    monkeypatch.setattr(
        main, "save_instance_metadata", lambda instance_id, meta: seen.update(meta=meta))
    monkeypatch.setattr(vmimage, "rootfs_from_qcow2", rootfs_from_qcow2)
    return types.SimpleNamespace(seen=seen, qcow2=qcow2, tmp=tmp_path)


def test_kernel_comes_from_the_image_when_none_is_given(system):
    result = invoke(f"--qcow2={system.qcow2}")
    assert result.exit_code == 0, result.output
    assert system.seen["qcow2"] == (str(system.qcow2), "vm1", True)
    assert system.seen["kernel"] == b"image kernel"
    cmdline = system.seen["cmdline"].split()
    assert "rootfstype=daxfs" in cmdline
    assert "rootflags=phys=0x1000,size=4096" in cmdline
    assert f"init={KERF_INIT_PATH}" in cmdline
    assert "rw" in cmdline
    assert "fstab=no" in cmdline
    assert "kerf.init=/sbin/init" in cmdline
    assert not any(w.startswith("kerf.entrypoint=") for w in cmdline)
    meta = system.seen["meta"]
    assert meta["rootfs"]["source"] == "qcow2"
    assert meta["rootfs"]["path"] == str(system.qcow2)
    assert meta["kernel"]["path"] == f"{system.qcow2}:/{KERNEL_NAME}"


def test_kernel_option_overrides_the_kernel_of_the_image(system):
    own = system.tmp / "own-kernel"
    own.write_bytes(b"own kernel")
    result = invoke(f"--qcow2={system.qcow2}", f"--kernel={own}")
    assert result.exit_code == 0, result.output
    assert system.seen["qcow2"][2] is False
    assert system.seen["kernel"] == b"own kernel"
    assert system.seen["meta"]["kernel"]["path"] == str(own)


def test_entrypoint_overrides_the_default_init(system):
    result = invoke(f"--qcow2={system.qcow2}", "--entrypoint=/usr/lib/systemd/systemd")
    assert result.exit_code == 0, result.output
    cmdline = system.seen["cmdline"].split()
    assert "kerf.init=/usr/lib/systemd/systemd" in cmdline
    assert "kerf.init=/sbin/init" not in cmdline


def test_malformed_image_is_reported(system, monkeypatch):
    def broken(path, name, want_kernel):
        raise Qcow2Error("not a qcow2 image (bad magic)")

    monkeypatch.setattr(vmimage, "rootfs_from_qcow2", broken)
    result = invoke(f"--qcow2={system.qcow2}")
    assert result.exit_code == 1
    assert "bad magic" in result.output
    assert "kernel" not in system.seen


def test_missing_qcow2_file_is_reported(system):
    result = invoke(f"--qcow2={system.tmp / 'missing.qcow2'}")
    assert result.exit_code == 3
    assert "does not exist" in result.output


@pytest.mark.parametrize("entrypoint", ["/sbin/init --debug", "sbin/init"])
def test_entrypoint_must_be_one_absolute_path(system, entrypoint):
    result = invoke(f"--qcow2={system.qcow2}", f"--entrypoint={entrypoint}")
    assert result.exit_code == 1
    assert "one absolute path" in result.output

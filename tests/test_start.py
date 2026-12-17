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

"""
Tests for the kerf start command.
"""

import os

import click
import pytest
from click.testing import CliRunner

from kerf.cli import main
from kerf.lockdown import LockdownError
from kerf.start import main as start_main
from kerf.start.main import build_ip_param, compose_cmdline, split_cmdline

DAXFS = 'rootfstype=daxfs init=/.kerf-init kerf.entrypoint="/bin/sleep 20" console=ttyMK0'
INITRAMFS = "root=/dev/vda console=ttyMK0"


@pytest.fixture(autouse=True)
def on_x86(monkeypatch):
    """What an architecture adds to every command line is tested on its own."""
    monkeypatch.setattr("platform.machine", lambda: "x86_64")


def test_start_is_the_boot_command():
    result = CliRunner().invoke(main, ["start", "--help"])
    assert result.exit_code == 0
    assert "Boot a multikernel instance" in result.output
    assert "kerf start web-server" in result.output


def test_quoted_parameters_stay_whole():
    assert split_cmdline(DAXFS) == [
        "rootfstype=daxfs",
        "init=/.kerf-init",
        'kerf.entrypoint="/bin/sleep 20"',
        "console=ttyMK0",
    ]


def _compose(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    base, has_initrd=False, lockdown=None, deny=None, entrypoint=None, append=None,
    console="ttyMK0",
):
    return compose_cmdline(base, has_initrd, console, lockdown, deny, entrypoint, append)


def test_console_is_added_to_a_command_line_without_one():
    assert _compose("root=/dev/vda")[0] == "root=/dev/vda console=ttyMK0"
    assert _compose("root=/dev/vda", console="ttynull")[0] == "root=/dev/vda console=ttynull"


@pytest.mark.parametrize("base, append", [
    ("root=/dev/vda console=ttyS0", None),
    ("root=/dev/vda", "console=ttyS0"),
])
def test_console_option_gives_way_to_a_console_already_set(base, append):
    cmdline, _ = _compose(base, append=append)

    assert "console=ttyMK0" not in cmdline and "console=ttyS0" in cmdline


def test_entrypoint_replaces_the_loaded_one():
    cmdline, request = _compose(DAXFS, entrypoint="/bin/sh -c 'exit 4'")

    assert request is None
    assert cmdline == (
        "rootfstype=daxfs init=/.kerf-init console=ttyMK0 "
        "kerf.entrypoint=\"/bin/sh -c 'exit 4'\""
    )


def test_entrypoint_needs_kerf_init_to_run_it():
    with pytest.raises(click.UsageError, match="--entrypoint needs kerf-init"):
        _compose(INITRAMFS, has_initrd=True, entrypoint="/bin/sh")


def test_append_goes_after_the_loaded_command_line():
    cmdline, _ = _compose(INITRAMFS, append="loglevel=7 quiet")

    assert cmdline == f"{INITRAMFS} loglevel=7 quiet"


def test_lockdown_adds_the_level():
    cmdline, request = _compose(INITRAMFS, lockdown="integrity")

    assert cmdline == f"{INITRAMFS} lockdown=integrity"
    assert request.level == "integrity" and not request.chained


def test_deny_with_kerf_init_as_pid_one_only_names_the_reasons():
    cmdline, request = _compose(DAXFS, lockdown="integrity", deny="kcore")

    assert cmdline == f"{DAXFS} lockdown=integrity kerf.deny=kcore"
    assert not request.chained


def test_deny_on_an_initramfs_spawn_runs_kerf_init_first_even_after_append():
    cmdline, request = _compose(
        INITRAMFS, has_initrd=True, lockdown="integrity", deny="kcore", append="rdinit=/sbin/init"
    )

    assert request.chained
    assert cmdline.endswith(
        "rdinit=/sbin/init lockdown=integrity kerf.deny=kcore "
        "rdinit=/.kerf-init kerf.init=/sbin/init"
    )


def test_what_the_architecture_requires_comes_last(monkeypatch):
    monkeypatch.setattr("platform.machine", lambda: "aarch64")

    cmdline, _ = _compose(INITRAMFS, lockdown="integrity", append="quiet")

    assert cmdline == f"{INITRAMFS} quiet lockdown=integrity irqchip.gicv3_pseudo_nmi=1"


def test_deny_without_kerf_init_anywhere_is_refused():
    with pytest.raises(LockdownError, match="--image, --rootfs-dir or --initrd"):
        _compose(INITRAMFS, lockdown="integrity", deny="kcore")


def test_lockdown_conflicting_with_the_loaded_command_line_is_refused():
    with pytest.raises(LockdownError, match="conflicts with lockdown=integrity"):
        _compose(f"{INITRAMFS} lockdown=integrity", lockdown="confidentiality")


class FakeInstance:
    """Stands in for kerf.instance in the start command."""

    def __init__(self, cmdline):
        self.base = cmdline
        self.started_with = []
        self.saved = []

    def open_instance(self, instance_id):
        assert instance_id == 3
        return os.open(os.devnull, os.O_RDONLY)

    def loaded_cmdline(self, fd):  # pylint: disable=unused-argument
        return self.base

    def start(self, fd, cmdline=None):  # pylint: disable=unused-argument
        self.started_with.append(cmdline)


@pytest.fixture(name="spawn")
def fixture_spawn(monkeypatch):
    fake = FakeInstance(INITRAMFS)
    metadata = {"kernel": {"path": "/boot/vmlinux"}, "initrd": None, "lockdown_lsm": False}
    monkeypatch.setattr(start_main, "instance", fake)
    monkeypatch.setattr(start_main, "resolve_instance", lambda name, instance_id: ("web", 3))
    monkeypatch.setattr(start_main, "load_instance_metadata", lambda instance_id: metadata)
    monkeypatch.setattr(
        start_main, "save_instance_metadata", lambda instance_id, record: fake.saved.append(record)
    )
    return fake


def test_start_without_options_boots_the_loaded_command_line(spawn):
    result = CliRunner().invoke(main, ["start", "web"])

    assert result.exit_code == 0
    assert spawn.started_with == [INITRAMFS]
    assert spawn.saved[-1]["last_run"] == {"cmdline": INITRAMFS, "lockdown": None}


def test_start_picks_the_console(spawn):
    spawn.base = "root=/dev/vda"

    result = CliRunner().invoke(main, ["start", "web", "--console=ttynull"])

    assert result.exit_code == 0
    assert spawn.started_with == ["root=/dev/vda console=ttynull"]


def test_start_with_lockdown_composes_warns_and_records(spawn):
    result = CliRunner().invoke(main, ["start", "web", "--lockdown=integrity"])

    assert result.exit_code == 0
    assert spawn.started_with == [f"{INITRAMFS} lockdown=integrity"]
    assert "does not appear to be built with the lockdown LSM" in result.output
    assert spawn.saved[-1]["last_run"]["lockdown"] == {
        "level": "integrity", "deny": [], "pinned": False,
    }


@pytest.mark.parametrize("args, message", [
    (["--deny=kcore"], "Error: --deny requires --lockdown=integrity"),
    (["--lockdown=integrity", "--deny=kcore"], "--image, --rootfs-dir or --initrd"),
    (["--lockdown=integrity", "--deny=kexec"], "--image, --rootfs-dir or --initrd"),
    (["--entrypoint=/bin/sh"], "--entrypoint needs kerf-init"),
])
def test_bad_requests_are_rejected_before_the_instance_is_started(spawn, args, message):
    result = CliRunner().invoke(main, ["start", "web", *args])

    assert result.exit_code == 2
    assert message in result.output
    assert not spawn.started_with


def test_lockdown_takes_only_the_two_kernel_levels():
    result = CliRunner().invoke(main, ["start", "web", "--lockdown=none"])

    assert result.exit_code == 2
    assert "integrity" in result.output and "confidentiality" in result.output


def test_lockdown_help_names_levels_and_reasons():
    output = CliRunner().invoke(main, ["start", "--help"]).output

    assert "--lockdown" in output and "--deny" in output
    assert "/dev/mem" in output
    for reason in ("kcore", "kprobes", "bpf-read-kernel", "dbg-read-kernel",
                   "perf", "tracefs", "xmon-rw", "xfrm-secret"):
        assert reason in output


def test_dhcp_on_a_named_interface_puts_it_in_the_device_field():
    param = build_ip_param("dhcp", None, "255.255.255.0", None, "enP9s0")
    assert param == "ip=:::::enP9s0:dhcp"
    assert param[3:].split(":")[5] == "enP9s0"


def test_dhcp_on_any_interface():
    assert build_ip_param("dhcp", None, "255.255.255.0", None, None) == "ip=dhcp"
    assert build_ip_param("DHCP", None, "255.255.255.0", "web", None) == "ip=::::web::dhcp"


def test_static_address():
    assert (build_ip_param("192.168.122.157", "192.168.122.1", "255.255.255.0", None, "enP9s0")
            == "ip=192.168.122.157::192.168.122.1:255.255.255.0::enP9s0:off")


def test_no_address_no_parameter():
    assert build_ip_param(None, None, "255.255.255.0", None, "eth0") is None


def test_static_address_defaults_its_netmask():
    assert (build_ip_param("10.0.0.2", None, None, None, "eth0")
            == "ip=10.0.0.2:::255.255.255.0::eth0:off")


@pytest.mark.parametrize("options, named", [
    (["--nic=eth0"], "--nic"),
    (["--gateway=10.0.0.1", "--hostname=web"], "--gateway, --hostname"),
    (["--netmask=255.255.0.0"], "--netmask"),
])
def test_network_options_without_an_address_are_rejected(options, named):
    result = CliRunner().invoke(main, ["start", "web", *options])

    assert result.exit_code == 2
    assert f"Error: {named} requires --ip (an address or dhcp)" in result.output


def test_start_puts_the_network_configuration_behind_append(spawn):
    result = CliRunner().invoke(
        main, ["start", "web", "--ip=10.0.0.2", "--nic=eth0", "--append=quiet"]
    )

    assert result.exit_code == 0
    assert spawn.started_with == [f"{INITRAMFS} quiet ip=10.0.0.2:::255.255.255.0::eth0:off"]


QCOW2 = "rootfstype=daxfs init=/.kerf-init rw fstab=no kerf.init=/sbin/init console=ttyMK0"


def test_entrypoint_cannot_replace_a_chained_init():
    with pytest.raises(click.UsageError, match="--qcow2"):
        _compose(QCOW2, entrypoint="/bin/sh")


def test_lockdown_works_on_a_spawn_that_hands_over_to_its_init():
    cmdline, request = _compose(QCOW2, lockdown="integrity")

    assert cmdline == f"{QCOW2} lockdown=integrity"
    assert not request.chained


def test_deny_on_a_spawn_that_hands_over_is_only_pinned():
    cmdline, request = _compose(QCOW2, lockdown="integrity", deny="kcore")

    assert cmdline == f"{QCOW2} lockdown=integrity kerf.deny=kcore"
    assert request.chained
    assert "root in the spawn" in request.warnings[0]

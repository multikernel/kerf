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
Tests for `kerf cpus`, the listing of physical CPU IDs.
"""

import pytest
from click.testing import CliRunner

from kerf.cpus import main
from kerf.cpus.main import CpuRow, cpu_rows, render
from kerf.models import (
    CPUAllocation,
    GlobalDeviceTree,
    HardwareInventory,
    MemoryAllocation,
)
from kerf.topology import Topology, format_cpu_id


def _pool(available, available_free=None, unclaimed=(), kinds=None):
    cpus = CPUAllocation(
        total=0,
        host_reserved=[],
        available=list(available),
        available_free=available_free,
        unclaimed=list(unclaimed),
        kinds=kinds or {},
    )
    memory = MemoryAllocation(total_bytes=0, host_reserved_bytes=0)
    hardware = HardwareInventory(cpus=cpus, memory=memory, devices={})
    return GlobalDeviceTree(hardware=hardware, instances={}, device_references={})


@pytest.fixture(name="arm64")
def _arm64(monkeypatch):
    monkeypatch.setattr("platform.machine", lambda: "aarch64")


@pytest.fixture(name="x86")
def _x86(monkeypatch):
    monkeypatch.setattr("platform.machine", lambda: "x86_64")


@pytest.mark.usefixtures("arm64")
def test_mpidrs_are_written_in_hex():
    assert format_cpu_id(0x10100) == "0x10100"


@pytest.mark.usefixtures("x86")
def test_apic_ids_are_written_in_decimal():
    assert format_cpu_id(128) == "128"


def test_without_a_pool_every_cpu_is_the_hosts():
    rows = cpu_rows({0: 0, 1: 0x100}, {0: 0, 0x100: 1}, None, {})

    assert rows == [
        CpuRow(physical=0, logical=0, node=0, kind=None, state="host (boot)"),
        CpuRow(physical=0x100, logical=1, node=1, kind=None, state="host"),
    ]


def test_rows_follow_the_logical_order_of_the_host():
    rows = cpu_rows({0: 8, 1: 0, 2: 4}, {}, None, {})

    assert [row.physical for row in rows] == [8, 0, 4]
    assert rows[0].state == "host (boot)"


def test_pool_cpus_show_who_holds_them():
    pool = _pool(available=[2, 3, 4], available_free=[3], unclaimed=[4])

    rows = cpu_rows({0: 0, 1: 1, 2: 2, 3: 3, 4: 4}, {}, pool, {2: "web"})

    assert [row.state for row in rows] == ["host (boot)", "host", "web", "pool", "pool (unclaimed)"]


def test_pool_cpus_the_host_stopped_reporting_come_last():
    pool = _pool(available=[130, 129])

    rows = cpu_rows({0: 0, 1: 200}, {0: 0, 200: 1}, pool, {})

    assert rows[2:] == [
        CpuRow(physical=129, logical=None, node=None, kind=None, state="pool"),
        CpuRow(physical=130, logical=None, node=None, kind=None, state="pool"),
    ]


@pytest.mark.usefixtures("arm64")
def test_table_names_the_id_of_the_architecture():
    out = render(cpu_rows({0: 0, 1: 0x100}, {0: 0, 0x100: 0}, None, {}))

    assert out.splitlines() == [
        "CPU  MPIDR  NODE  STATE",
        "0    0x0    0     host (boot)",
        "1    0x100  0     host",
    ]


@pytest.mark.usefixtures("x86")
def test_table_has_a_kind_column_only_where_cpus_differ():
    pool = _pool(available=[1], kinds={0: 0, 1: 1})
    plain = render(cpu_rows({0: 0, 1: 1}, {}, None, {}))
    mixed = render(cpu_rows({0: 0, 1: 1}, {}, pool, {}))

    assert plain.splitlines()[0] == "CPU  APIC ID  NODE  STATE"
    assert mixed.splitlines() == [
        "CPU  APIC ID  NODE  KIND  STATE",
        "0    0        -     0     host (boot)",
        "1    1        -     1     pool",
    ]


def _run(monkeypatch, physical_of, pool=None, owners=None, topo=None):
    monkeypatch.setattr(main, "logical_to_physical", lambda: physical_of)
    topo = topo or Topology("sysfs", {cpu: 0 for cpu in physical_of.values()}, lambda cpu: cpu, False)
    monkeypatch.setattr(main, "read_topology", lambda: topo)
    monkeypatch.setattr(main, "read_current_pool", lambda manager: pool)
    monkeypatch.setattr(main, "instance_cpus", lambda: owners or {})
    return CliRunner().invoke(main.cpus)


@pytest.mark.usefixtures("arm64")
def test_command_lists_the_host_before_any_pool_exists(monkeypatch):
    result = _run(monkeypatch, {0: 0, 1: 1})

    assert result.exit_code == 0
    assert result.output.splitlines()[1:] == ["0    0x0    0     host (boot)", "1    0x1    0     host"]


@pytest.mark.usefixtures("arm64")
def test_command_lists_the_pool_and_its_instances(monkeypatch):
    pool = _pool(available=[0x100, 0x101], available_free=[0x101])

    result = _run(monkeypatch, {0: 0, 4: 0x100, 5: 0x101}, pool, {0x100: "web"})

    assert result.exit_code == 0
    assert result.output.splitlines()[2:] == ["4    0x100  0     web", "5    0x101  0     pool"]


def test_command_fails_where_no_cpu_id_can_be_read(monkeypatch):
    result = _run(monkeypatch, {})

    assert result.exit_code == 1
    assert "Could not read the physical CPU IDs" in result.output


@pytest.mark.usefixtures("x86")
def test_table_has_a_core_column_where_smt_is_known():
    out = render(cpu_rows({0: 0, 1: 1}, {0: 0, 1: 0}, None, {}, cores={0: 0, 1: 0}))

    assert out.splitlines() == [
        "CPU  APIC ID  NODE  CORE  STATE",
        "0    0        0     0     host (boot)",
        "1    1        0     0     host",
    ]


@pytest.mark.usefixtures("x86")
def test_pool_cpus_get_their_node_and_core_from_firmware(monkeypatch):
    pool = _pool(available=[2, 3], available_free=[2, 3])
    topo = Topology("acpi", {0: 0, 1: 0, 2: 1, 3: 1}, lambda cpu: cpu >> 1, True)

    result = _run(monkeypatch, {0: 0, 1: 1}, pool, topo=topo)

    assert result.exit_code == 0
    assert result.output.splitlines()[3:] == ["-    2        1     2     pool", "-    3        1     2     pool"]

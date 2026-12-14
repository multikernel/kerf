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
Tests for `kerf show` baseline hardware display.
"""

import pytest

from kerf.models import (
    CPUAllocation,
    DeviceInfo,
    GlobalDeviceTree,
    HardwareInventory,
    MemoryAllocation,
    PoolMemoryRegion,
)
from kerf.show.main import (
    _display_kernel_metadata,
    describe_placement,
    display_baseline_info,
    display_instance_info,
)
from kerf.topology import Topology


def _tree(cpus, memory):
    hardware = HardwareInventory(cpus=cpus, memory=memory, devices={})
    return GlobalDeviceTree(hardware=hardware, instances={}, device_references={})


def _cpus(available_free=None):
    return CPUAllocation(
        total=32,
        host_reserved=[0, 1, 2, 3],
        available=list(range(4, 32)),
        available_free=available_free,
    )


def test_lists_every_pool_chunk_with_its_node(capsys, monkeypatch):
    memory = MemoryAllocation(
        total_bytes=16 * 1024**3,
        host_reserved_bytes=2 * 1024**3,
        regions=[
            PoolMemoryRegion(base=0x100000000, size=4 * 1024**3, node=0),
            PoolMemoryRegion(base=0x200000000, size=6 * 1024**3, node=1),
            PoolMemoryRegion(base=0x300000000, size=1 * 1024**3, node=-1),
        ],
    )
    monkeypatch.setattr(
        "kerf.show.main.get_pool_allocated_bytes",
        lambda: (0x100000000, 11 * 1024**3, 3 * 1024**3),
    )

    display_baseline_info(_tree(_cpus(), memory))
    out = capsys.readouterr().out

    assert "Chunk:           0x100000000  4.00 GB node 0" in out
    assert "Chunk:           0x200000000  6.00 GB node 1" in out
    assert "Chunk:           0x300000000  1.00 GB" in out
    assert "0x300000000  1.00 GB node" not in out
    assert "Pool Allocated:  3.00 GB" in out
    assert "Pool Available:  8.00 GB" in out


def test_no_allocation_summary_without_iomem(capsys, monkeypatch):
    memory = MemoryAllocation(
        total_bytes=0,
        host_reserved_bytes=0,
        regions=[PoolMemoryRegion(base=0x100000000, size=4 * 1024**3, node=0)],
    )
    monkeypatch.setattr("kerf.show.main.get_pool_allocated_bytes", lambda: None)

    display_baseline_info(_tree(_cpus(), memory))
    out = capsys.readouterr().out

    assert "Pool Allocated" not in out
    assert "Pool Available" not in out


def test_memory_total_and_host_reserved_hidden_when_zero(capsys, monkeypatch):
    memory = MemoryAllocation(
        total_bytes=0,
        host_reserved_bytes=0,
        regions=[PoolMemoryRegion(base=0x100000000, size=4 * 1024**3, node=0)],
    )
    monkeypatch.setattr("kerf.show.main.get_pool_allocated_bytes", lambda: None)

    display_baseline_info(_tree(_cpus(), memory))
    out = capsys.readouterr().out

    # The CPU section prints its own Total and Host Reserved lines; only
    # the memory ones (GB-suffixed) are suppressed when the value is 0.
    assert "GB) " not in out
    for line in out.splitlines():
        assert not line.strip().startswith("Total:") or "GB" not in line
        assert not line.strip().startswith("Host Reserved:") or "GB" not in line


def test_memory_total_and_host_reserved_shown_when_nonzero(capsys, monkeypatch):
    memory = MemoryAllocation(
        total_bytes=16 * 1024**3,
        host_reserved_bytes=2 * 1024**3,
        regions=[PoolMemoryRegion(base=0x100000000, size=4 * 1024**3, node=0)],
    )
    monkeypatch.setattr("kerf.show.main.get_pool_allocated_bytes", lambda: None)

    display_baseline_info(_tree(_cpus(), memory))
    out = capsys.readouterr().out

    assert "Total:           16.00 GB" in out
    assert "Host Reserved:   2.00 GB" in out


def test_cpu_pool_and_available_split_when_free_subset_known(capsys, monkeypatch):
    memory = MemoryAllocation(total_bytes=0, host_reserved_bytes=0, regions=[])
    monkeypatch.setattr("kerf.show.main.get_pool_allocated_bytes", lambda: None)

    display_baseline_info(_tree(_cpus(available_free=list(range(4, 20))), memory))
    out = capsys.readouterr().out

    assert "Pool CPUs:       28 cpus" in out
    assert "Available CPUs:  16 cpus" in out


def test_cpu_available_line_kept_when_free_subset_unknown(capsys, monkeypatch):
    memory = MemoryAllocation(total_bytes=0, host_reserved_bytes=0, regions=[])
    monkeypatch.setattr("kerf.show.main.get_pool_allocated_bytes", lambda: None)

    display_baseline_info(_tree(_cpus(available_free=None), memory))
    out = capsys.readouterr().out

    assert "Available:       28 cpus" in out
    assert "Pool CPUs" not in out
    assert "Available CPUs" not in out


def test_pool_without_chunks_says_so(capsys, monkeypatch):
    memory = MemoryAllocation(total_bytes=0, host_reserved_bytes=0, regions=[])
    monkeypatch.setattr("kerf.show.main.get_pool_allocated_bytes", lambda: None)

    display_baseline_info(_tree(_cpus(), memory))
    out = capsys.readouterr().out

    assert "No memory pool configured" in out
    assert "Chunk:" not in out


def test_cpu_host_reserved_hidden_when_the_kernel_reports_none(capsys, monkeypatch):
    # A read-back describes the pool, not the host, and lists no reserved CPU.
    cpus = CPUAllocation(total=32, host_reserved=[], available=list(range(4, 32)))
    memory = MemoryAllocation(total_bytes=0, host_reserved_bytes=0, regions=[])
    monkeypatch.setattr("kerf.show.main.get_pool_allocated_bytes", lambda: None)

    display_baseline_info(_tree(cpus, memory))

    assert "Host Reserved:" not in capsys.readouterr().out


def _nic(iommu_base=None):
    return DeviceInfo(name="pci_0000_09_00_0", compatible="", device_type="pci",
                      pci_id="0000:09:00.0", label="enp9s0", iommu_base=iommu_base)


def test_instance_devices_show_their_iommu_unit(capsys):
    display_instance_info({"name": "web", "id": "1", "status": "active",
                           "devices": {"pci_0000_09_00_0": _nic(0xFED90000)}})
    out = capsys.readouterr().out

    assert "pci_0000_09_00_0:" in out
    assert "Label:         enp9s0" in out
    assert "PCI ID:        0000:09:00.0" in out
    assert "IOMMU Unit:    0xfed90000" in out
    assert "Compatible:" not in out


def test_no_iommu_line_for_a_device_without_one(capsys):
    display_instance_info({"name": "web", "devices": {"pci_0000_09_00_0": _nic()}})

    assert "IOMMU Unit" not in capsys.readouterr().out


@pytest.mark.parametrize("lockdown, row", [
    ({"level": "confidentiality", "deny": []}, "confidentiality"),
    ({"level": "integrity", "deny": ["kcore", "xfrm-secret"]},
     "integrity, deny kcore,xfrm-secret"),
    ({"level": "integrity", "deny": ["kcore"], "pinned": True},
     "integrity, deny kcore (pinned, spawn root can lift it)"),
])
def test_shows_the_lockdown_a_spawn_was_last_started_with(lockdown, row, capsys):
    _display_kernel_metadata(
        {"kernel": {"path": "/boot/vmlinux"}, "last_run": {"lockdown": lockdown}}
    )

    assert f"    {'Lockdown':15} {row}\n" in capsys.readouterr().out


@pytest.mark.parametrize("metadata", [
    {"kernel": {"path": "/boot/vmlinux"}},
    {"kernel": {"path": "/boot/vmlinux"}, "last_run": None},
    {"kernel": {"path": "/boot/vmlinux"}, "last_run": {"lockdown": None}},
])
def test_no_lockdown_row_when_none_was_requested(metadata, capsys):
    _display_kernel_metadata(metadata)

    assert "Lockdown" not in capsys.readouterr().out


_CHUNKS = [
    PoolMemoryRegion(base=0x100000000, size=4 * 1024**3, node=0),
    PoolMemoryRegion(base=0x200000000, size=4 * 1024**3, node=1),
]
_TOPO = Topology("acpi", {cpu: 0 if cpu < 8 else 1 for cpu in range(16)}, lambda cpu: cpu >> 1, True)


def test_show_names_the_home_node(capsys):
    placement = describe_placement([8, 9, 10, 11], [(0x200000000, 2 * 1024**3)], _CHUNKS, _TOPO)
    display_instance_info({"name": "web", "id": "1"}, placement=placement)
    out = capsys.readouterr().out

    assert "Node:            1" in out
    assert "CPUs:            8-11 (4 CPUs, 2 cores)" in out
    assert "Memory:          2.00 GB" in out


def test_show_flags_cpus_off_the_home_node(capsys):
    placement = describe_placement([6, 7, 8, 9], [(0x200000000, 2 * 1024**3)], _CHUNKS, _TOPO)
    display_instance_info({"name": "db", "id": "2"}, placement=placement)

    assert "CPUs:            6-9 (4 CPUs, 2 cores; 6-7 on node 0)" in capsys.readouterr().out


def test_show_without_node_information_says_nothing_of_nodes(capsys):
    topo = Topology("sysfs", {}, lambda cpu: cpu, False)
    placement = describe_placement([4, 5], [], [], topo)
    display_instance_info({"name": "web", "id": "1"}, placement=placement)
    out = capsys.readouterr().out

    assert "Node:" not in out
    assert "CPUs:            4-5 (2 CPUs)" in out

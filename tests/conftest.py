# Copyright 2025 Multikernel Technologies, Inc.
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
Pytest configuration and fixtures for kerf tests.
"""

import struct
import sys
from pathlib import Path

import libfdt

import pytest

# Add src to path for imports
src_path = Path(__file__).parent.parent / "src"
sys.path.insert(0, str(src_path))

# pylint: disable=wrong-import-position
from kerf.models import (
    GlobalDeviceTree,
    HardwareInventory,
    CPUAllocation,
    MemoryAllocation,
    PoolMemoryRegion,
    DeviceInfo,
    Instance,
    InstanceResources,
    InstanceConfig,
    WorkloadType,
)
from kerf.init import main as init_main
from kerf.create import main as create_main
from kerf.update import main as update_main
from kerf.topology import Topology


@pytest.fixture(autouse=True)
def boot_cpu_is_zero(monkeypatch):
    """Keep init from reading the real host's boot CPU."""
    monkeypatch.setattr(init_main, "get_boot_cpu_from_system", lambda: 0)


@pytest.fixture(autouse=True)
def on_x86(monkeypatch):
    """Physical CPU IDs are written per architecture; a test of another one asks for it."""
    monkeypatch.setattr("platform.machine", lambda: "x86_64")


@pytest.fixture(autouse=True)
def no_host_topology(monkeypatch):
    """Keep placement from reading the real host's firmware and /proc/iomem."""
    monkeypatch.setattr(create_main, "read_topology", lambda: Topology("sysfs", {}, lambda cpu: cpu, False))
    monkeypatch.setattr(create_main, "free_bytes_by_node", lambda _chunks: {})
    monkeypatch.setattr(update_main, "read_topology", lambda: Topology("sysfs", {}, lambda cpu: cpu, False))
    monkeypatch.setattr(update_main, "instance_memory_regions", lambda _name: [])
    monkeypatch.setattr(create_main, "instance_cpus", dict)
    monkeypatch.setattr(update_main, "instance_cpus", dict)
    monkeypatch.setattr(init_main, "read_topology", lambda: Topology("sysfs", {}, lambda cpu: cpu, False))


@pytest.fixture
def sample_hardware():
    """Create sample hardware inventory for testing."""
    cpus = CPUAllocation(total=32, host_reserved=[0, 1, 2, 3], available=list(range(4, 32)))

    memory = MemoryAllocation(
        total_bytes=16 * 1024**3,  # 16GB
        host_reserved_bytes=2 * 1024**3,  # 2GB
        regions=[PoolMemoryRegion(base=0x80000000, size=14 * 1024**3, node=0)],  # 14GB
    )

    devices = {
        "eth0": DeviceInfo(
            name="eth0",
            compatible="intel,i40e",
            pci_id="0000:01:00.0",
            sriov_vfs=8,
            host_reserved_vf=0,
            available_vfs=[1, 2, 3, 4, 5, 6, 7],
        )
    }

    return HardwareInventory(cpus=cpus, memory=memory, devices=devices)


@pytest.fixture
def sample_instances():
    """Create sample instances for testing."""
    return {
        "web-server": Instance(
            name="web-server",
            id=1,
            resources=InstanceResources(
                cpus=[4, 5, 6, 7],
                memory_base=0x80000000,
                memory_bytes=2 * 1024**3,  # 2GB
                devices=["eth0_vf1"],
            ),
            config=InstanceConfig(
                workload_type=WorkloadType.WEB_SERVER,
                enable_pgo=True,
                pgo_profile="/var/lib/mk/web_server.profdata",
            ),
        ),
        "database": Instance(
            name="database",
            id=2,
            resources=InstanceResources(
                cpus=[8, 9, 10, 11, 12, 13, 14, 15],
                memory_base=0x100000000,
                memory_bytes=8 * 1024**3,  # 8GB
                devices=["eth0_vf2"],
            ),
            config=InstanceConfig(workload_type=WorkloadType.DATABASE_OLTP, enable_numa=True),
        ),
    }


@pytest.fixture
def sample_tree(sample_hardware, sample_instances):  # pylint: disable=redefined-outer-name
    """Create sample GlobalDeviceTree for testing."""
    return GlobalDeviceTree(
        hardware=sample_hardware, instances=sample_instances, device_references={}
    )


@pytest.fixture
def pool_dtb():
    """Build a baseline DTB with CPUs 4 and 5; build(sw) adds to /resources."""

    def make(build):
        sw = libfdt.FdtSw()
        sw.finish_reservemap()
        sw.begin_node("")
        sw.property_string("compatible", "linux,multikernel-host")
        sw.begin_node("resources")
        sw.property("cpus", struct.pack(">QQ", 4, 5))
        build(sw)
        sw.end_node()
        sw.end_node()
        fdt = sw.as_fdt()
        fdt.pack()
        return bytes(fdt.as_bytearray())

    return make

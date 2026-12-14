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

"""kerf update growing and shrinking an instance by whole cores on its node."""

import contextlib
import struct

import libfdt
import pytest
from click.testing import CliRunner

from kerf.models import PoolMemoryRegion
from kerf.topology import Topology
from kerf.update import main

GB = 1 << 30
NODE0_CHUNK = 0x80000000
NODE1_CHUNK = 0x480000000


def _instance_dtb(cpus):
    sw = libfdt.FdtSw()
    sw.finish_reservemap()
    sw.begin_node("")
    sw.property_string("compatible", "multikernel-v1")
    sw.property_string("model", "web")
    sw.property_u32("id", 3)
    sw.begin_node("resources")
    sw.property_u64("memory-base", NODE1_CHUNK)
    sw.property_u64("memory-bytes", GB)
    sw.property("cpus", struct.pack(f">{len(cpus)}Q", *cpus))
    sw.end_node()
    sw.end_node()
    fdt = sw.as_fdt()
    fdt.pack()
    return bytes(fdt.as_bytearray())


class _Manager:
    def __init__(self, tree, cpus):
        self.tree = tree
        self.cpus = cpus

    def has_instance(self, name):
        return name == "web"

    def read_baseline(self):
        return self.tree

    def read_instance_dtb(self, _name):
        return _instance_dtb(self.cpus)


@pytest.fixture(name="setup")
def _setup(sample_tree, monkeypatch):
    """Instance web holds CPUs 16-19 with its memory on node 1; 4-15 are lent, 20-31 free."""
    sample_tree.hardware.memory.regions = [
        PoolMemoryRegion(base=NODE0_CHUNK, size=4 * GB, node=0),
        PoolMemoryRegion(base=NODE1_CHUNK, size=4 * GB, node=1),
    ]

    def install(cpus=(16, 17, 18, 19)):
        manager = _Manager(sample_tree, list(cpus))
        monkeypatch.setattr(main, "DeviceTreeManager", lambda: manager)
        return manager

    nodes = {cpu: 0 if cpu < 16 else 1 for cpu in range(32)}
    monkeypatch.setattr(main, "read_topology", lambda: Topology("acpi", nodes, lambda cpu: cpu >> 1, True))
    monkeypatch.setattr(main, "instance_memory_regions", lambda _name: [(NODE1_CHUNK, GB)])
    monkeypatch.setattr(main, "get_memory_granule", lambda: 128 << 20)
    install()
    return install


def _update(*args):
    return CliRunner().invoke(main.update, ["web", "--dry-run", *args])


def _cpus(output):
    line = next(line for line in output.splitlines() if line.strip().startswith("CPUs:"))
    return [int(cpu) for cpu in line.split(":", 1)[1].split(",")]


@pytest.mark.usefixtures("setup")
def test_cores_grows_on_the_home_node():
    result = _update("--cores=3")

    assert result.exit_code == 0, result.output
    assert _cpus(result.output) == [16, 17, 18, 19, 20, 21]


@pytest.mark.usefixtures("setup")
def test_cores_shrinks_the_highest_cores():
    result = _update("--cores=1")

    assert result.exit_code == 0, result.output
    assert _cpus(result.output) == [16, 17]


def test_cores_refuses_a_partial_core_instance(setup):
    setup(cpus=(16, 17, 18))
    result = _update("--cores=3")

    assert result.exit_code == 1
    assert "--cpus" in result.output


@pytest.mark.usefixtures("setup")
def test_cores_and_cpus_are_exclusive():
    assert _update("--cores=3", "--cpus=16-21").exit_code == 2


@pytest.mark.usefixtures("setup")
def test_cores_fails_when_the_home_node_is_full(sample_tree):
    sample_tree.instances["database"].resources.cpus = list(range(20, 32))
    result = _update("--cores=3")

    assert result.exit_code == 1
    assert "node 1" in result.output


@pytest.mark.usefixtures("setup")
def test_memory_grows_only_on_the_home_node(monkeypatch):
    def free_range(_size, _align, chunk_bases=None):
        return NODE0_CHUNK if chunk_bases is None or NODE0_CHUNK in chunk_bases else None
    monkeypatch.setattr(main, "find_free_range_from_iomem", free_range)
    result = _update("--memory=2GB")

    assert result.exit_code == 1
    assert "node 1" in result.output


@pytest.mark.usefixtures("setup")
def test_cpus_off_the_home_node_warns(sample_tree):
    sample_tree.instances["database"].resources.cpus = list(range(8, 14))
    result = _update("--cpus=16-19,14-15")

    assert "on node 0" in result.output
    assert "on node 1" in result.output


@pytest.mark.usefixtures("setup")
def test_cores_stays_on_the_cpus_node_when_chunks_have_none(sample_tree):
    for chunk in sample_tree.hardware.memory.regions:
        object.__setattr__(chunk, "node", -1)
    sample_tree.instances["database"].resources.cpus = list(range(8, 12))
    result = _update("--cores=3")

    assert result.exit_code == 0, result.output
    assert _cpus(result.output) == [16, 17, 18, 19, 20, 21]

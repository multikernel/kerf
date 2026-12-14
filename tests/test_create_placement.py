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

"""kerf create placing an instance on whole cores of one NUMA node."""

import pytest
from click.testing import CliRunner

from kerf.create import main
from kerf.topology import Topology

GB = 1 << 30


class _Manager:
    def __init__(self, tree):
        self.tree = tree
        self.created = None

    def has_instance(self, _name):
        return False

    def read_baseline(self):
        return self.tree

    def apply_operation(self, operation):
        self.created = operation(self.tree).instances["web"]
        return "tx_1"


def _two_nodes():
    """Pool CPUs 4-31 of sample_tree: 4-15 on node 0, 16-31 on node 1, two threads a core."""
    nodes = {cpu: 0 if cpu < 16 else 1 for cpu in range(32)}
    return Topology("acpi", nodes, lambda cpu: cpu >> 1, True)


@pytest.fixture(name="manager")
def _manager(sample_tree, monkeypatch):
    manager = _Manager(sample_tree)
    monkeypatch.setattr(main, "DeviceTreeManager", lambda: manager)
    monkeypatch.setattr(main, "read_topology", _two_nodes)
    monkeypatch.setattr(main, "free_bytes_by_node", lambda _chunks: {0: 8 * GB, 1: 8 * GB})
    return manager


def _create(*args):
    return CliRunner().invoke(main.create, ["web", "--memory=1GB", *args])


def test_cores_places_whole_cores_on_one_node(manager):
    result = _create("--cores=2")

    assert result.exit_code == 0, result.output
    assert manager.created.resources.cpus == [16, 17, 18, 19]
    assert manager.created.resources.numa_node == 1


def test_dry_run_names_the_node_and_cores(manager):  # pylint: disable=unused-argument
    result = _create("--cores=2", "--dry-run")

    assert result.exit_code == 0, result.output
    assert "Node: 1" in result.output
    assert "(4 CPUs, 2 cores)" in result.output


@pytest.mark.usefixtures("manager")
def test_cores_on_a_full_node_fail():
    result = _create("--cores=1", "--node=0")

    assert result.exit_code == 1
    assert "node 0" in result.output


@pytest.mark.usefixtures("manager")
def test_cpu_count_is_gone():
    assert _create("--cpu-count=2").exit_code == 2


@pytest.mark.usefixtures("manager")
def test_cpus_and_cores_are_exclusive():
    assert _create("--cpus=16-17", "--cores=1").exit_code == 2


@pytest.mark.usefixtures("manager")
def test_node_conflicting_with_cpus_fails():
    result = _create("--cpus=20-21", "--node=0")

    assert result.exit_code == 1
    assert "node 1" in result.output


def test_cpus_set_the_node(manager):
    assert _create("--cpus=20-21").exit_code == 0
    assert manager.created.resources.numa_node == 1


def test_split_core_warns(manager):
    manager.tree.instances["web-server"].resources.cpus = [4, 5, 6]
    manager.tree.instances["database"].resources.cpus = list(range(9, 16))
    result = _create("--cpus=7-8")

    assert result.exit_code == 0, result.output
    assert "CPU 7 shares a core with CPU 6 (web-server)" in result.output
    assert "CPU 8 shares a core with CPU 9 (database)" in result.output


@pytest.mark.usefixtures("manager")
def test_cpus_on_a_node_without_room_fail(monkeypatch):
    monkeypatch.setattr(main, "free_bytes_by_node", lambda _chunks: {0: 8 * GB, 1: GB // 2})
    result = _create("--cpus=20-21")

    assert result.exit_code == 1
    assert "node 1" in result.output.lower()


def test_no_topology_writes_no_numa_nodes(manager, monkeypatch):
    monkeypatch.setattr(main, "read_topology", lambda: Topology("sysfs", {}, lambda cpu: cpu, False))
    monkeypatch.setattr(main, "free_bytes_by_node", lambda _chunks: {})

    assert _create("--cores=2").exit_code == 0
    assert manager.created.resources.numa_node is None
    assert manager.created.resources.cpus == [16, 17]


def test_split_core_warns_against_live_instances(manager, monkeypatch):
    manager.tree.instances.clear()
    manager.tree.hardware.cpus.available_free = [7] + list(range(16, 32))
    monkeypatch.setattr(main, "instance_cpus", lambda: {6: "db"})
    result = _create("--cpus=7")

    assert result.exit_code == 0, result.output
    assert "CPU 7 shares a core with CPU 6 (db)" in result.output


def test_create_prints_the_node_and_cores_it_chose(manager):  # pylint: disable=unused-argument
    result = _create("--cores=2")

    assert result.exit_code == 0, result.output
    assert "Node: 1" in result.output
    assert "(4 CPUs, 2 cores)" in result.output


@pytest.mark.usefixtures("manager")
def test_cores_warns_when_smt_is_unknown(monkeypatch):
    nodes = {cpu: 0 if cpu < 16 else 1 for cpu in range(32)}
    monkeypatch.setattr(main, "read_topology", lambda: Topology("acpi", nodes, lambda cpu: cpu, False))
    result = _create("--cores=2")

    assert result.exit_code == 0, result.output
    assert "SMT siblings are unknown" in result.output

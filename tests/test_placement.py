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

"""Picking whole cores on one NUMA node for an instance."""

import pytest

from kerf.exceptions import ResourceError
from kerf.placement import (
    HOST,
    cpu_list_warnings,
    cpu_owners,
    grow_cores,
    node_of_cpus,
    partial_cores,
    pick_cores,
    shrink_cores,
    whole_free_cores,
)

GB = 1 << 30
UNIVERSE = set(range(16))


class StubTopology:
    """CPUs 0-15, two threads per core, node 0 for 0-7 and node 1 for 8-15."""

    def __init__(self, threads=2, nodes=True):
        self.threads = threads
        self.nodes = nodes

    def node(self, cpu):
        return (0 if cpu < 8 else 1) if self.nodes else None

    def core(self, cpu):
        return cpu // self.threads

    def cores(self, cpus):
        groups = {}
        for cpu in cpus:
            groups.setdefault(self.core(cpu), []).append(cpu)
        return {min(m): sorted(m) for m in groups.values()}


TOPO = StubTopology()
MEMORY = {0: 8 * GB, 1: 8 * GB}


def _pick(free, count, kinds=None, memory=None, node=None, topo=TOPO):
    return pick_cores(topo, UNIVERSE, set(free), kinds or {}, MEMORY if memory is None else memory,
                      count, GB, node)


def test_cores_are_whole():
    assert whole_free_cores(TOPO, UNIVERSE, {2, 3, 4}) == {2: [2, 3]}


def test_core_shared_with_host_is_not_eligible():
    assert 0 not in whole_free_cores(TOPO, UNIVERSE, set(range(1, 16)))


def test_picks_the_node_with_most_free_cores():
    placement = _pick({4, 5, 6, 7, 8, 9, 10, 11, 12, 13}, 2)

    assert placement.node == 1
    assert len(placement.cpus) == 4
    assert all(cpu >= 8 for cpu in placement.cpus)


def test_ties_go_to_the_lowest_node():
    assert _pick({4, 5, 6, 7, 8, 9, 10, 11}, 2).node == 0


def test_node_without_enough_memory_is_skipped():
    placement = _pick({4, 5, 6, 7, 8, 9, 10, 11, 12, 13}, 2, memory={0: 8 * GB, 1: GB // 2})

    assert placement.node == 0


def test_explicit_node_is_honored():
    assert _pick(set(range(16)), 1, node=1).cpus == [8, 9]


def test_explicit_node_without_room_fails():
    with pytest.raises(ResourceError, match="node 1"):
        _pick({0, 1, 2, 3, 8, 9}, 2, node=1)


def test_failure_says_what_each_node_lacks():
    with pytest.raises(ResourceError) as err:
        _pick({0, 1, 8, 9}, 2)

    assert "node 0: 1 free core" in str(err.value)
    assert "node 1: 1 free core" in str(err.value)


def test_takes_a_run_of_cores_over_the_lowest():
    topo = StubTopology(nodes=False)
    placement = pick_cores(topo, set(range(12)), {2, 3, 6, 7, 8, 9}, {}, {}, 2, GB)

    assert placement.cpus == [6, 7, 8, 9]


def test_stays_within_one_kind():
    kinds = {cpu: 0 if cpu < 4 else 1 for cpu in range(8)}
    with pytest.raises(ResourceError):
        _pick({2, 3, 4, 5}, 2, kinds=kinds, node=0)
    placement = _pick({2, 3, 4, 5, 6, 7}, 2, kinds=kinds, node=0)

    assert {kinds[cpu] for cpu in placement.cpus} == {1}


def test_no_node_information_still_places():
    placement = _pick({0, 1, 2, 3}, 2, memory={}, topo=StubTopology(nodes=False))

    assert placement.node is None
    assert placement.cpus == [0, 1, 2, 3]


def test_smt_off_counts_each_cpu_as_a_core():
    assert len(_pick({4, 5, 6}, 3, topo=StubTopology(threads=1)).cpus) == 3


def test_node_of_cpus_follows_the_lowest_placed_cpu():
    assert node_of_cpus(TOPO, [9, 7]) == 0
    assert node_of_cpus(StubTopology(nodes=False), [9]) is None


def test_warns_when_cpus_span_nodes():
    warnings = cpu_list_warnings(TOPO, UNIVERSE, [6, 7, 8, 9], {}, 0)

    assert any("on node 0" in w and "on node 1" in w for w in warnings)


def test_warns_when_cpus_are_off_the_given_node():
    warnings = cpu_list_warnings(TOPO, UNIVERSE, [8, 9], {}, 0)

    assert warnings == ["CPUs [8, 9] are on node 1, not node 0"]


def test_warns_for_a_sibling_held_by_another_instance():
    warnings = cpu_list_warnings(TOPO, UNIVERSE, [3, 4, 5], {2: "db"}, 0)

    assert warnings == ["CPU 3 shares a core with CPU 2 (db)"]


def test_warns_for_a_sibling_held_by_the_host():
    warnings = cpu_list_warnings(TOPO, UNIVERSE, [1], {0: HOST}, 0)

    assert warnings == ["CPU 1 shares a core with CPU 0 (host)"]


def test_no_warning_for_a_free_sibling():
    assert not cpu_list_warnings(TOPO, UNIVERSE, [4], {}, 0)


def test_partial_cores_lists_half_held_cores():
    assert partial_cores(TOPO, UNIVERSE, [2, 3, 5]) == [[4, 5]]


def test_shrink_drops_the_highest_cores():
    assert shrink_cores(TOPO, [2, 3, 4, 5, 6, 7], 1) == [2, 3]


def test_grow_adds_cores_on_the_home_node():
    grown = grow_cores(TOPO, UNIVERSE, set(range(4, 16)), {}, [2, 3], 2, 0)

    assert grown == [2, 3, 4, 5]


def test_grow_fails_when_home_node_is_full():
    with pytest.raises(ResourceError, match="node 0"):
        grow_cores(TOPO, UNIVERSE, set(range(8, 16)), {}, [2, 3], 2, 0)


def test_unknown_memory_nodes_skip_the_memory_check():
    assert _pick({8, 9}, 1, memory={-1: 0}).node == 1


def _live_tree(sample_tree, free):
    """The root read-back: pool membership and the kernel's free list, no instances."""
    sample_tree.instances.clear()
    sample_tree.hardware.cpus.available_free = sorted(free)
    return sample_tree


def test_pool_cpu_lent_to_an_unlisted_instance_has_an_owner(sample_tree):
    tree = _live_tree(sample_tree, set(range(5, 32)))

    assert cpu_owners(tree, {})[4] == "another instance"
    assert cpu_owners(tree, {4: "db"})[4] == "db"
    assert 5 not in cpu_owners(tree, {})

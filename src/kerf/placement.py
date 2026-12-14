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
Where an instance's CPUs go.

An instance lives on one NUMA node and holds whole SMT cores: threads of
one core share caches and execution units, and on x86 a fault parks every
thread of the core, so two owners of one core slow, observe and take
down each other.
"""

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .exceptions import ResourceError
from .resources import get_available_cpus, known_cpu_ids
from .topology import format_cpu_id, format_cpu_ids

HOST = "host"
OTHER_INSTANCE = "another instance"
SMT_UNKNOWN = ("SMT siblings are unknown, so each CPU counts as a core "
               "and a core may end up shared")


@dataclass(frozen=True)
class Placement:
    """The CPUs picked for an instance and the node they are on."""

    node: Optional[int]
    cpus: List[int]


def whole_free_cores(topo, universe: Set[int], free: Set[int]) -> Dict[int, List[int]]:
    """
    The cores every thread of which is a free pool CPU.

    Args:
        topo: Topology to group CPUs by
        universe: Every CPU the host and the pool know of
        free: Pool CPUs no instance holds

    Returns:
        Members of each such core, keyed by its lowest physical ID
    """
    return {key: members for key, members in topo.cores(universe | free).items()
            if all(cpu in free for cpu in members)}


def _core_node(topo, members: List[int]) -> Optional[int]:
    return topo.node(members[0])


def _choose(topo, universe: Set[int], cores: Dict[int, List[int]], count: int) -> List[int]:
    """Take count cores, a run of neighbours where there is one, else the lowest."""
    order = sorted(topo.cores(universe | {c for m in cores.values() for c in m}))
    position = {key: i for i, key in enumerate(order)}
    keys = sorted(cores)
    picked = keys[:count]
    for i in range(len(keys) - count + 1):
        window = keys[i:i + count]
        if position[window[-1]] - position[window[0]] == count - 1:
            picked = window
            break
    return sorted(cpu for key in picked for cpu in cores[key])


def _describe_room(eligible: Dict[Tuple[Optional[int], int], Dict[int, List[int]]],
                   free_memory: Dict[int, int]) -> str:
    by_node: Dict[Optional[int], int] = {}
    for (node, _), cores in eligible.items():
        by_node[node] = by_node.get(node, 0) + len(cores)
    for node in free_memory:
        by_node.setdefault(node, 0)
    lines = []
    for node in sorted(by_node, key=lambda n: -1 if n is None else n):
        name = "no node" if node is None else f"node {node}"
        count = by_node[node]
        room = f"{name}: {count} free core{'' if count == 1 else 's'}"
        if node is not None:
            room += f", {free_memory.get(node, 0) >> 20} MB free"
        lines.append(room)
    return "; ".join(lines) or "no free cores"


def _by_node_and_kind(topo, cores: Dict[int, List[int]], kinds: Dict[int, int]):
    groups: Dict[Tuple[Optional[int], int], Dict[int, List[int]]] = {}
    for key, members in cores.items():
        group = (_core_node(topo, members), kinds.get(members[0], 0))
        groups.setdefault(group, {})[key] = members
    return groups


def pick_cores(topo, universe: Set[int], free: Set[int], kinds: Dict[int, int],
               free_memory: Dict[int, int], count: int, memory_bytes: int,
               node: Optional[int] = None) -> Placement:
    """
    Pick count whole cores of one kind on one node for a new instance.

    The node with the most free cores wins, spreading instances over the
    sockets; ties go to the lowest node and then the lowest kind. A node
    has to hold the instance's memory as well, since the kernel will not
    take it from another one.

    Args:
        topo: Topology of the host
        universe: Every CPU the host and the pool know of
        free: Pool CPUs no instance holds
        kinds: CPU kind per physical ID where the machine has several
        free_memory: Free pool bytes per node
        count: Cores wanted
        memory_bytes: Memory the instance will ask for
        node: The node the user named, if any

    Returns:
        The node and the CPUs, every thread of every core

    Raises:
        ResourceError: If no node has the cores and the memory
    """
    eligible = _by_node_and_kind(topo, whole_free_cores(topo, universe, free), kinds)
    nodes_known = any(topo.node(cpu) is not None for cpu in universe)
    memory_known = any(n >= 0 for n in free_memory)

    def fits(group: Tuple[Optional[int], int]) -> bool:
        group_node, _ = group
        if node is not None and group_node != node:
            return False
        if len(eligible[group]) < count:
            return False
        if not nodes_known:
            return True
        if group_node is None:
            return False
        return not memory_known or free_memory.get(group_node, 0) >= memory_bytes

    candidates = [g for g in eligible if fits(g)]
    if not candidates:
        where = f" on node {node}" if node is not None else " on any one node"
        raise ResourceError(
            f"Cannot place {count} whole core{'' if count == 1 else 's'} and "
            f"{memory_bytes >> 20} MB{where}: {_describe_room(eligible, free_memory)}"
        )
    best = min(candidates, key=lambda g: (-len(eligible[g]), -1 if g[0] is None else g[0], g[1]))
    return Placement(node=best[0], cpus=_choose(topo, universe, eligible[best], count))


def cpu_owners(tree, lent: Dict[int, str]) -> Dict[int, str]:
    """
    Who holds each CPU that is not free in the pool: an instance, or the host.

    Args:
        tree: The pool; the kernel's root read-back lists no instances
        lent: CPU to instance name, for the instances the kernel lists

    Returns:
        Owner of every CPU that is not free; a lent CPU of an instance not
        in lent is held by OTHER_INSTANCE
    """
    pool = set(tree.hardware.cpus.available) | set(tree.hardware.cpus.unclaimed)
    owners = {cpu: HOST for cpu in known_cpu_ids(tree) - pool}
    owners.update({cpu: OTHER_INSTANCE for cpu in pool - get_available_cpus(tree)})
    for name, instance in tree.instances.items():
        for cpu in instance.resources.cpus:
            owners[cpu] = name
    owners.update(lent)
    return owners


def node_of_cpus(topo, cpus: Iterable[int]) -> Optional[int]:
    """The node of the lowest CPU that has one, which the instance's memory follows."""
    for cpu in sorted(cpus):
        node = topo.node(cpu)
        if node is not None:
            return node
    return None


def cpu_list_warnings(topo, universe: Set[int], cpus: List[int], owners: Dict[int, str],
                      node: Optional[int]) -> List[str]:
    """
    What is wrong with a CPU list someone chose by hand.

    Args:
        topo: Topology of the host
        universe: Every CPU the host and the pool know of
        cpus: The CPUs asked for
        owners: Who holds each CPU that is not free: an instance or HOST
        node: The node the instance's memory is on

    Returns:
        One message per CPU split off its core or node
    """
    warnings = []
    on_node: Dict[int, List[int]] = {}
    for cpu in sorted(cpus):
        cpu_node = topo.node(cpu)
        if cpu_node is not None:
            on_node.setdefault(cpu_node, []).append(cpu)
    if len(on_node) > 1:
        spread = ", ".join(f"{format_cpu_ids(ids)} on node {n}" for n, ids in sorted(on_node.items()))
        warnings.append(f"CPUs {spread}; memory follows node {node}")
    elif on_node and node is not None and node not in on_node:
        cpu_node, ids = next(iter(on_node.items()))
        warnings.append(f"CPUs {format_cpu_ids(ids)} are on node {cpu_node}, not node {node}")

    wanted = set(cpus)
    for members in topo.cores(universe | wanted).values():
        held = [cpu for cpu in members if cpu in wanted]
        if not held or len(held) == len(members):
            continue
        for other in members:
            if other not in wanted and other in owners:
                warnings.append(
                    f"CPU {format_cpu_id(held[0])} shares a core with "
                    f"CPU {format_cpu_id(other)} ({owners[other]})"
                )
    return warnings


def partial_cores(topo, universe: Set[int], cpus: List[int]) -> List[List[int]]:
    """The cores of which cpus holds some threads but not all."""
    wanted = set(cpus)
    return [members for _, members in sorted(topo.cores(universe | wanted).items())
            if 0 < len(wanted.intersection(members)) < len(members)]


def shrink_cores(topo, held: List[int], count: int) -> List[int]:
    """An instance's CPUs after it gives back all but count cores, the highest first."""
    cores = sorted(topo.cores(held).items())
    return sorted(cpu for _, members in cores[:count] for cpu in members)


def grow_cores(topo, universe: Set[int], free: Set[int], kinds: Dict[int, int],
               held: List[int], count: int, node: Optional[int]) -> List[int]:
    """
    An instance's CPUs after it grows to count cores on its own node.

    Raises:
        ResourceError: If the node has too few free cores of the instance's kind
    """
    need = count - len(topo.cores(held))
    kind = kinds.get(min(held), 0) if held else 0
    eligible = {key: members for key, members in whole_free_cores(topo, universe, free).items()
                if kinds.get(members[0], 0) == kind
                and (node is None or _core_node(topo, members) == node)}
    if len(eligible) < need:
        where = f"node {node}" if node is not None else "the pool"
        raise ResourceError(
            f"Cannot add {need} core{'' if need == 1 else 's'}: {where} has "
            f"{len(eligible)} free core{'' if len(eligible) == 1 else 's'} of this kind"
        )
    return sorted(held + _choose(topo, universe, eligible, need))

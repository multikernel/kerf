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
Resource allocation utilities.

This module provides helper functions for resource allocation operations.
These utilities assist with allocating CPUs, memory, and devices when
creating or updating kernel instances.
"""

import re
from pathlib import Path
from typing import Dict, List, Set, Optional, Tuple

import libfdt

from .models import GlobalDeviceTree, PoolMemoryRegion
from .exceptions import ResourceError
from .topology import cpu_id_name, format_cpu_ids, logical_to_physical

IOMEM_PATH = "/proc/iomem"

#: iomem resource name the kernel registers every pool chunk under.
MULTIKERNEL_POOL_NAME = "Multikernel Memory Pool"

#: iomem resource name of the pool park table, nested in the chunk holding it.
MULTIKERNEL_PARK_NAME = "Multikernel Park Table"

_IOMEM_RANGE_RE = re.compile(r"([0-9a-fA-F]+)-([0-9a-fA-F]+)\s*:\s*(.*)")


def _parse_iomem_regions(iomem_path: str) -> List[Tuple[int, int, str]]:
    """Return (base, end, name) tuples for every range line in /proc/iomem."""
    regions = []
    try:
        path = Path(iomem_path)
        if not path.exists():
            return regions
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                match = _IOMEM_RANGE_RE.search(line)
                if match:
                    base = int(match.group(1), 16)
                    end = int(match.group(2), 16)
                    regions.append((base, end, match.group(3).strip()))
    except (OSError, IOError, ValueError):
        pass
    # Without CAP_SYS_ADMIN the kernel zeroes every address in the file
    if all(base == 0 and end == 0 for base, end, _ in regions):
        return []
    return regions


def _pool_chunks(regions: List[Tuple[int, int, str]]) -> List[Tuple[int, int]]:
    """Pick the pool chunks out of already parsed /proc/iomem regions."""
    return [
        (base, end - base + 1)
        for base, end, name in regions
        if MULTIKERNEL_POOL_NAME in name
    ]


def _chunk_children(regions: List[Tuple[int, int, str]],
                    chunks: List[Tuple[int, int]]) -> List[Tuple[int, int, int]]:
    """Map every region nested in a pool chunk to (chunk_base, base, end)."""
    children = []
    for base, end, name in regions:
        if MULTIKERNEL_POOL_NAME in name:
            continue
        for chunk_base, chunk_size in chunks:
            if chunk_base <= base and end <= chunk_base + chunk_size - 1:
                children.append((chunk_base, base, end))
                break
    return children


def get_instance_regions_from_iomem(instance_id: int, name: str,
                                    iomem_path: str = IOMEM_PATH) -> List[Tuple[int, int]]:
    """
    List an instance's memory regions, oldest first.

    The kernel names each region mk-instance-<id>-<name>-region-<n> in
    /proc/iomem, numbering them in the order they were added.

    Returns:
        (base_address, size_bytes) tuples
    """
    pattern = re.compile(rf"mk-instance-{instance_id}-{re.escape(name)}-region-(\d+)$")
    found = []
    for base, end, region_name in _parse_iomem_regions(iomem_path):
        match = pattern.fullmatch(region_name)
        if match:
            found.append((int(match.group(1)), base, end - base + 1))
    return [(base, size) for _, base, size in sorted(found)]


def get_pool_chunks_from_iomem(iomem_path: str = IOMEM_PATH) -> List[Tuple[int, int]]:
    """
    List every multikernel pool chunk registered in /proc/iomem.

    Returns:
        (base_address, size_bytes) tuples in /proc/iomem order
    """
    return _pool_chunks(_parse_iomem_regions(iomem_path))


DEVICE_TREE_PATH = "/sys/fs/multikernel/device_tree"
MEMORY_BLOCK_SIZE_PATH = "/sys/devices/system/memory/block_size_bytes"
MEMORY_BLOCK_SIZE_FALLBACK = 128 << 20


def get_memory_granule(tree_path: str = DEVICE_TREE_PATH,
                       block_size_path: str = MEMORY_BLOCK_SIZE_PATH) -> int:
    """
    The unit memory added to an instance comes in: its base and size are
    multiples of it.

    The kernel publishes the unit memory moves into or out of it in, in its
    own device tree, and an instance's kernel is taken to use the same. A
    kernel that publishes nothing takes memory in whole memory blocks only.
    """
    try:
        with open(tree_path, "rb") as f:
            fdt = libfdt.Fdt(f.read())
        granule = fdt.getprop(0, "memory-granule").as_uint64()
        if granule and not granule & (granule - 1):
            return granule
    except (OSError, libfdt.FdtException):
        pass
    try:
        with open(block_size_path, encoding="utf-8") as f:
            return int(f.read().strip(), 16)
    except (OSError, ValueError):
        return MEMORY_BLOCK_SIZE_FALLBACK


def find_free_range_from_iomem(size: int, align: int,
                               iomem_path: str = IOMEM_PATH,
                               chunk_bases: Optional[Set[int]] = None) -> Optional[int]:
    """
    Pick where memory added to an instance goes.

    The kernel adds exactly the range an overlay names, inside one pool
    chunk, and the instance's kernel takes it in aligned blocks. Every
    region nested in a chunk counts as used. The highest free range is
    picked: a kernel pads the end of its boot RAM to 64 MB in its resource
    tree and cannot add memory that overlaps the padding, and the kernel
    places boot RAM from the bottom of the pool.

    Args:
        chunk_bases: Search only the chunks starting at these addresses

    Returns:
        The base address of the range, or None when no chunk has room
    """
    regions = _parse_iomem_regions(iomem_path)
    chunks = [c for c in _pool_chunks(regions) if chunk_bases is None or c[0] in chunk_bases]
    children = _chunk_children(regions, chunks)
    best = None
    for chunk_base, chunk_size in chunks:
        cursor = chunk_base
        gaps = []
        for _, base, end in sorted(c for c in children if c[0] == chunk_base):
            gaps.append((cursor, base))
            cursor = max(cursor, end + 1)
        gaps.append((cursor, chunk_base + chunk_size))
        for start, end in gaps:
            base = (end - size) // align * align
            if base >= start and (best is None or base > best):
                best = base
    return best


def free_bytes_by_node(chunks: List[PoolMemoryRegion],
                       iomem_path: str = IOMEM_PATH) -> Dict[int, int]:
    """
    Free pool memory per NUMA node.

    The kernel allocates an instance's memory on the node it is asked for
    and nowhere else, so kerf checks the node has room before asking.

    Args:
        chunks: The live pool chunks, with their nodes
        iomem_path: Path to read instead of /proc/iomem

    Returns:
        Free bytes per node; chunks without a node count under -1
    """
    regions = _parse_iomem_regions(iomem_path)
    bases = {chunk.base for chunk in chunks}
    used: Dict[int, List[Tuple[int, int]]] = {}
    for chunk_base, base, end in _chunk_children(regions, [(c.base, c.size) for c in chunks]):
        if chunk_base in bases:
            used.setdefault(chunk_base, []).append((base, end + 1))

    free: Dict[int, int] = {}
    for chunk in chunks:
        taken, cursor = 0, chunk.base
        for start, end in sorted(used.get(chunk.base, [])):
            start = max(start, cursor)
            if end > start:
                taken += end - start
                cursor = end
        free[chunk.node] = free.get(chunk.node, 0) + chunk.size - taken
    return free


def home_node(regions: List[Tuple[int, int]],
              chunks: List[PoolMemoryRegion]) -> Optional[int]:
    """
    The NUMA node an instance lives on: where most of its memory is.

    Args:
        regions: The instance's (base, size) memory regions
        chunks: The live pool chunks, with their nodes

    Returns:
        The node, ties to the lowest, or None when no region is on a known node
    """
    on_node: Dict[int, int] = {}
    for base, size in regions:
        for chunk in chunks:
            if chunk.node >= 0 and chunk.base <= base < chunk.base + chunk.size:
                on_node[chunk.node] = on_node.get(chunk.node, 0) + size
                break
    if not on_node:
        return None
    return min(on_node, key=lambda node: (-on_node[node], node))


def get_busy_chunks_from_iomem(iomem_path: str = IOMEM_PATH) -> Set[int]:
    """
    Find the pool chunks that still hold an allocation.

    A chunk with any nested region cannot be returned to the host, so the
    pool diff avoids picking it when it has a choice. The park table is
    not counted: what it pins depends on the pool's CPUs, see
    get_park_chunks_from_iomem().

    Returns:
        Base addresses of the chunks with at least one child region
    """
    regions = [r for r in _parse_iomem_regions(iomem_path) if r[2] != MULTIKERNEL_PARK_NAME]
    return {chunk_base for chunk_base, _, _ in _chunk_children(regions, _pool_chunks(regions))}


def get_park_chunks_from_iomem(iomem_path: str = IOMEM_PATH) -> Set[int]:
    """
    Find the pool chunk that holds the park table.

    Pool CPUs wait in the park table, so the kernel keeps its chunk until
    the pool has no CPU left, and then frees the table with the chunk.

    Returns:
        Base addresses of the chunks holding the park table
    """
    regions = _parse_iomem_regions(iomem_path)
    park = [r for r in regions if r[2] == MULTIKERNEL_PARK_NAME]
    return {chunk_base for chunk_base, _, _ in _chunk_children(park, _pool_chunks(regions))}


def get_memory_pool_from_iomem(iomem_path: str = IOMEM_PATH) -> Optional[Tuple[int, int]]:
    """
    Get the first multikernel memory pool chunk from /proc/iomem.

    Returns:
        (base_address, size_bytes) or None if the pool is not registered
    """
    chunks = get_pool_chunks_from_iomem(iomem_path)
    return chunks[0] if chunks else None


def get_pool_allocated_bytes(iomem_path: str = IOMEM_PATH) -> Optional[Tuple[int, int, int]]:
    """
    Compute pool usage from /proc/iomem, the single source of truth.

    Every region nested inside a pool chunk (instance memory, daxfs
    heaps, ...) counts as allocated. Overlapping and nested child regions
    are merged so nothing is double counted.

    Returns:
        (first_chunk_base, pool_bytes, allocated_bytes), or None if the
        pool is not registered in /proc/iomem
    """
    regions = _parse_iomem_regions(iomem_path)
    chunks = _pool_chunks(regions)
    if not chunks:
        return None

    allocated = 0
    current_base = current_end = None
    for _, base, end in sorted(_chunk_children(regions, chunks), key=lambda c: c[1:]):
        if current_base is None:
            current_base, current_end = base, end
        elif base <= current_end + 1:
            current_end = max(current_end, end)
        else:
            allocated += current_end - current_base + 1
            current_base, current_end = base, end
    if current_base is not None:
        allocated += current_end - current_base + 1

    return (chunks[0][0], sum(size for _, size in chunks), allocated)


def get_available_cpus(tree: GlobalDeviceTree) -> Set[int]:
    """
    Get set of CPUs available for allocation (not allocated to any instance).

    The kernel's own free list wins when the tree carries one: the root
    read-back has no instances section, so deriving free CPUs from pool
    membership alone would hand out CPUs that are already lent out.

    Args:
        tree: GlobalDeviceTree to analyze

    Returns:
        Set of available CPU IDs
    """
    allocated = get_allocated_cpus(tree)

    free = tree.hardware.cpus.available_free
    if free is not None:
        return set(free) - allocated

    return set(tree.hardware.cpus.available) - allocated


def known_cpu_ids(tree: GlobalDeviceTree) -> Set[int]:
    """
    Physical IDs of every CPU of the machine.

    The host stops reporting the CPUs it gave to the pool on x86, so both
    have to be asked.
    """
    return set(logical_to_physical().values()) | set(tree.hardware.cpus.available)


def get_allocated_cpus(tree: GlobalDeviceTree) -> Set[int]:
    """
    Get set of CPUs currently allocated to instances.

    Args:
        tree: GlobalDeviceTree to analyze

    Returns:
        Set of allocated CPU IDs
    """
    allocated = set()
    for instance in tree.instances.values():
        allocated.update(instance.resources.cpus)
    return allocated


def get_allocated_memory_regions_from_iomem(
    iomem_path: str = IOMEM_PATH,
) -> List[tuple[int, int]]:
    """
    Get list of allocated memory regions from /proc/iomem.

    Reads actual memory allocations from the kernel (source of truth).
    Expected format: "40000000-463fffff : mk-instance-1-web-server-region-0"

    Returns:
        List of (base_address, size_bytes) tuples
    """
    return [
        (base, end - base + 1)
        for base, end, name in _parse_iomem_regions(iomem_path)
        if "mk-instance-" in name
    ]


def get_allocated_memory_regions(tree: GlobalDeviceTree) -> List[tuple[int, int]]:
    """
    Get list of allocated memory regions (base, size) tuples.

    This function can use either the tree (for validation/dry-run) or
    /proc/iomem (for actual kernel state). For actual allocations,
    prefer get_allocated_memory_regions_from_iomem().

    Args:
        tree: GlobalDeviceTree to analyze

    Returns:
        List of (base_address, size_bytes) tuples
    """
    regions = []
    for instance in tree.instances.values():
        if instance.resources.memory_base > 0:  # Only include if memory_base is set
            regions.append((instance.resources.memory_base, instance.resources.memory_bytes))
    return regions


def chunk_containing(
    tree: GlobalDeviceTree, base: int, size: int
) -> Optional[PoolMemoryRegion]:
    """
    Find the pool chunk that holds a whole memory region.

    Args:
        tree: GlobalDeviceTree carrying the live pool chunks
        base: Base address of the region
        size: Size of the region in bytes

    Returns:
        The chunk containing the region, or None if no single chunk holds it
    """
    for chunk in tree.hardware.memory.regions:
        if chunk.base <= base and base + size <= chunk.base + chunk.size:
            return chunk
    return None


def validate_cpu_allocation(
    tree: GlobalDeviceTree, requested_cpus: List[int], exclude_instance: Optional[str] = None
) -> None:
    """
    Validate that requested CPUs are available for allocation.

    Args:
        tree: GlobalDeviceTree to analyze
        requested_cpus: List of CPU IDs to allocate
        exclude_instance: Instance name to exclude from conflict check
                         (for update operations)

    Raises:
        ResourceError: If CPUs are not available or invalid
    """
    available_cpus = get_available_cpus(tree)

    # Add back CPUs from excluded instance (for updates)
    if exclude_instance and exclude_instance in tree.instances:
        exclude_cpus = set(tree.instances[exclude_instance].resources.cpus)
        available_cpus.update(exclude_cpus)

    requested_set = set(requested_cpus)

    # Check all requested APIC IDs exist in hardware
    hardware_cpus = set(tree.hardware.cpus.available)
    invalid_cpus = requested_set - hardware_cpus
    if invalid_cpus:
        raise ResourceError(
            f"Invalid {cpu_id_name()}s requested: {format_cpu_ids(sorted(invalid_cpus))}. "
            f"Available {cpu_id_name()}s: {format_cpu_ids(sorted(hardware_cpus))}"
        )

    # Check APIC IDs are available
    unavailable = requested_set - available_cpus
    if unavailable:
        # Find which instances are using these APIC IDs
        conflicts = []
        for instance in tree.instances.values():
            if instance.name == exclude_instance:
                continue
            conflict_cpus = set(instance.resources.cpus) & unavailable
            if conflict_cpus:
                conflicts.append(f"{instance.name} uses {cpu_id_name()}s {format_cpu_ids(sorted(conflict_cpus))}")

        conflict_msg = ", ".join(conflicts) if conflicts else "allocated to other instances"
        raise ResourceError(f"{cpu_id_name()}s {format_cpu_ids(sorted(unavailable))} are not available ({conflict_msg})")


def find_next_instance_id(tree: GlobalDeviceTree) -> int:
    """
    Find next available instance ID.

    Args:
        tree: GlobalDeviceTree to analyze

    Returns:
        Next available ID (1-511 range)

    Raises:
        ResourceError: If no IDs available
    """
    existing_ids = {inst.id for inst in tree.instances.values() if inst.id is not None}

    # Find first available ID in range 1-511
    for instance_id in range(1, 512):
        if instance_id not in existing_ids:
            return instance_id

    raise ResourceError("No available instance IDs (all 1-511 are in use)")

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
Host CPU topology, as sysfs and /proc/cpuinfo describe it.

Multikernel names CPUs by their physical IDs, the one thing all kernels on
a machine agree on: APIC ids on x86, MPIDR affinity values on arm64 and
hart IDs on RISC-V.
"""

import os
import platform
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

NODE_ROOT = "/sys/devices/system/node"
CPUINFO = "/proc/cpuinfo"
CPU_ROOT = "/sys/devices/system/cpu"
MADT = "/sys/firmware/acpi/tables/APIC"
SRAT = "/sys/firmware/acpi/tables/SRAT"
DT_ROOT = "/sys/firmware/devicetree/base"
MEMORY_ROOT = "/sys/devices/system/memory"
CPUID_DEV = "/dev/cpu/0/cpuid"

# ACPI MADT: the table header, and the GICC entry that describes an arm64 CPU
MADT_HEADER_SIZE = 44
MADT_GICC = 0x0B
MADT_GICC_UID = 8
MADT_GICC_MPIDR = 68
MADT_GICC_ENABLED = 1

SRAT_HEADER_SIZE = 48
SRAT_APIC = 0
SRAT_MEMORY = 1
SRAT_X2APIC = 2
SRAT_GICC = 3
SRAT_ENABLED = 1

CPUID_LEVEL_SMT = 1

_NODE_DIR = re.compile(r"^node(\d+)$")
_MEMORY_DIR = re.compile(r"^memory(\d+)$")
_CORE_DIR = re.compile(r"^core\d+$")
_THREAD_DIR = re.compile(r"^thread\d+$")


def cpu_id_name() -> str:
    """What this machine calls a physical CPU ID, for messages."""
    arch = platform.machine().lower()
    if arch in ("aarch64", "arm64"):
        return "MPIDR"
    if arch == "riscv64":
        return "hart ID"
    return "APIC ID"


def format_cpu_id(cpu: int) -> str:
    """Write a physical CPU ID the way its architecture does."""
    # An MPIDR packs one affinity level per byte, which only hex shows.
    if cpu_id_name() == "MPIDR":
        return hex(cpu)
    return str(cpu)


def format_cpu_ids(cpus: Iterable[int]) -> str:
    """Write a list of physical CPU IDs, in the order given."""
    return "[" + ", ".join(format_cpu_id(cpu) for cpu in cpus) + "]"


def format_cpu_ranges(cpus: Iterable[int]) -> str:
    """Render APIC ids the way they are written on the command line."""
    parts = []
    for cpu in sorted(set(cpus)):
        if parts and cpu == parts[-1][1] + 1:
            parts[-1][1] = cpu
        else:
            parts.append([cpu, cpu])
    return ",".join(
        format_cpu_id(a) if a == b else f"{format_cpu_id(a)}-{format_cpu_id(b)}" for a, b in parts
    )


def _parse_cpulist(text: str) -> List[int]:
    """Expand a sysfs cpulist ("0-3,8") into logical CPU numbers."""
    cpus: List[int] = []
    for part in text.strip().split(","):
        part = part.strip()
        if not part:
            continue
        try:
            if "-" in part:
                start, _, end = part.partition("-")
                cpus.extend(range(int(start), int(end) + 1))
            else:
                cpus.append(int(part))
        except ValueError:
            continue
    return cpus


def logical_to_apic(cpuinfo_path: str = CPUINFO) -> Dict[int, int]:
    """
    Map logical CPU number to APIC id.

    Args:
        cpuinfo_path: Path to read instead of /proc/cpuinfo

    Returns:
        Mapping of logical CPU number to APIC id, empty if unreadable
    """
    mapping: Dict[int, int] = {}
    processor: Optional[int] = None
    try:
        with open(cpuinfo_path, "r", encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.partition(":")
                if not sep:
                    continue
                key, value = key.strip(), value.strip()
                if key == "processor":
                    processor = _int_or_none(value)
                elif key == "apicid" and processor is not None:
                    apic = _int_or_none(value)
                    if apic is not None:
                        mapping[processor] = apic
                    processor = None
    except OSError:
        return {}
    return mapping


def _madt_mpidrs(madt_path: str) -> Dict[int, int]:
    """Map ACPI processor UID to MPIDR from the MADT's GICC entries."""
    try:
        with open(madt_path, "rb") as f:
            madt = f.read()
    except OSError:
        return {}

    mpidr_of: Dict[int, int] = {}
    offset = MADT_HEADER_SIZE
    while offset + 2 <= len(madt):
        entry_type, length = madt[offset], madt[offset + 1]
        if length < 2:
            break
        if entry_type == MADT_GICC and length >= MADT_GICC_MPIDR + 8:
            uid, flags = struct.unpack_from("<II", madt, offset + MADT_GICC_UID)
            if flags & MADT_GICC_ENABLED:
                mpidr_of[uid] = struct.unpack_from("<Q", madt, offset + MADT_GICC_MPIDR)[0]
        offset += length
    return mpidr_of


@dataclass(frozen=True)
class SratInfo:
    """What the SRAT says: proximity domain per physical CPU ID, and per memory range."""

    cpu_domains: Dict[int, int]
    memory: List[Tuple[int, int, int]]


def _srat_entry(table: bytes, offset: int, entry_type: int, uid_mpidr: Dict[int, int]):
    """Decode one SRAT entry into ("cpu", id, domain), ("memory", (base, size), domain) or None."""
    if entry_type == SRAT_APIC:
        low, apic, flags = struct.unpack_from("<BBI", table, offset + 2)
        if flags & SRAT_ENABLED:
            high = int.from_bytes(table[offset + 9:offset + 12], "little")
            return "cpu", apic, low | high << 8
    elif entry_type == SRAT_X2APIC:
        domain, apic, flags = struct.unpack_from("<III", table, offset + 4)
        if flags & SRAT_ENABLED:
            return "cpu", apic, domain
    elif entry_type == SRAT_GICC:
        domain, uid, flags = struct.unpack_from("<III", table, offset + 2)
        if flags & SRAT_ENABLED and uid in uid_mpidr:
            return "cpu", uid_mpidr[uid], domain
    elif entry_type == SRAT_MEMORY:
        domain = struct.unpack_from("<I", table, offset + 2)[0]
        base, size = struct.unpack_from("<QQ", table, offset + 8)
        flags = struct.unpack_from("<I", table, offset + 28)[0]
        if flags & SRAT_ENABLED:
            return "memory", (base, size), domain
    return None


def read_srat(srat_path: str = SRAT, madt_path: str = MADT) -> Optional[SratInfo]:
    """
    Read the proximity domain of every CPU and memory range from the ACPI SRAT.

    The SRAT describes CPUs the host does not run as well as those it
    does, which is what places a pool CPU once the host has let it go.

    Args:
        srat_path: File to read instead of /sys/firmware/acpi/tables/SRAT
        madt_path: MADT that turns the processor UIDs of arm64 entries into MPIDRs

    Returns:
        The domains, or None if there is no readable SRAT
    """
    try:
        with open(srat_path, "rb") as f:
            table = f.read()
    except OSError:
        return None
    if len(table) < SRAT_HEADER_SIZE:
        return None

    uid_mpidr: Optional[Dict[int, int]] = None
    cpu_domains: Dict[int, int] = {}
    memory: List[Tuple[int, int, int]] = []
    offset = SRAT_HEADER_SIZE
    while offset + 2 <= len(table):
        entry_type, length = table[offset], table[offset + 1]
        if length < 2 or offset + length > len(table):
            break
        if entry_type == SRAT_GICC and uid_mpidr is None:
            uid_mpidr = _madt_mpidrs(madt_path)
        decoded = _srat_entry(table, offset, entry_type, uid_mpidr or {})
        if decoded and decoded[0] == "cpu":
            cpu_domains[decoded[1]] = decoded[2]
        elif decoded:
            memory.append((decoded[1][0], decoded[1][1], decoded[2]))
        offset += length
    return SratInfo(cpu_domains=cpu_domains, memory=memory)


def logical_to_mpidr(cpu_root: str = CPU_ROOT, madt_path: str = MADT) -> Dict[int, int]:
    """
    Map logical CPU number to MPIDR affinity on arm64, or hart ID on RISC-V.

    /proc/cpuinfo does not carry it. A CPU's device tree node does, in its
    reg, and on an ACPI host the MADT does, keyed by the processor UID that
    the CPU's firmware node reports. Both stay in sysfs for a CPU that was
    given to the pool, unlike its /proc/cpuinfo entry on x86.

    Args:
        cpu_root: Directory to read instead of /sys/devices/system/cpu
        madt_path: File to read instead of /sys/firmware/acpi/tables/APIC

    Returns:
        Mapping of logical CPU number to MPIDR, empty if unreadable
    """
    mapping: Dict[int, int] = {}
    madt: Optional[Dict[int, int]] = None
    try:
        entries = os.listdir(cpu_root)
    except OSError:
        return {}

    for entry in entries:
        match = re.fullmatch(r"cpu(\d+)", entry)
        if not match:
            continue
        cpu, cpu_dir = int(match.group(1)), os.path.join(cpu_root, entry)
        try:
            with open(os.path.join(cpu_dir, "of_node", "reg"), "rb") as f:
                reg = f.read()
            if len(reg) in (4, 8):
                mapping[cpu] = int.from_bytes(reg, "big")
            continue
        except OSError:
            pass
        try:
            with open(os.path.join(cpu_dir, "firmware_node", "uid"), "r", encoding="utf-8") as f:
                uid = int(f.read().strip())
        except (OSError, ValueError):
            continue
        if madt is None:
            madt = _madt_mpidrs(madt_path)
        if uid in madt:
            mapping[cpu] = madt[uid]
    return mapping


def logical_to_physical(
    cpuinfo_path: str = CPUINFO, cpu_root: str = CPU_ROOT, madt_path: str = MADT
) -> Dict[int, int]:
    """
    Map logical CPU number to the physical ID multikernel names the CPU by.

    Returns:
        APIC ids where /proc/cpuinfo has them, MPIDRs otherwise; empty if
        neither can be read
    """
    return logical_to_apic(cpuinfo_path) or logical_to_mpidr(cpu_root, madt_path)


def _int_or_none(value: str) -> Optional[int]:
    try:
        return int(value)
    except ValueError:
        return None


@dataclass(frozen=True)
class HostPaths:
    """Where the host describes its CPUs; tests point these at fakes."""

    cpuinfo: str = CPUINFO
    cpu_root: str = CPU_ROOT
    node_root: str = NODE_ROOT
    madt: str = MADT
    srat: str = SRAT
    dt_root: str = DT_ROOT
    memory_root: str = MEMORY_ROOT
    cpuid_dev: str = CPUID_DEV


class Topology:
    """The NUMA node and SMT core of every CPU the host or its firmware knows."""

    def __init__(self, source: str, nodes: Dict[int, int], core_of: Callable[[int], int],
                 smt_known: bool, default_node: Optional[int] = None):
        self.source = source
        self.smt_known = smt_known
        self._nodes = nodes
        self._core_of = core_of
        self._default_node = default_node

    def node(self, cpu: int) -> Optional[int]:
        """NUMA node of a physical CPU ID, or None if nothing places it."""
        return self._nodes.get(cpu, self._default_node)

    def core(self, cpu: int) -> int:
        """A key that SMT siblings share and no other CPU has."""
        return self._core_of(cpu)

    def cores(self, cpus: Iterable[int]) -> Dict[int, List[int]]:
        """Group CPUs by core, keyed by the lowest physical ID of each group."""
        groups: Dict[int, List[int]] = {}
        for cpu in cpus:
            groups.setdefault(self.core(cpu), []).append(cpu)
        return {min(members): sorted(members) for members in groups.values()}

    def placed(self) -> Dict[int, int]:
        """Every CPU the topology names a node for."""
        return dict(self._nodes)


_TopologyParts = Tuple[str, Dict[int, int], Callable[[int], int], bool]


def _read_int(path: str, base: int = 10) -> Optional[int]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return int(f.read().strip(), base)
    except (OSError, ValueError):
        return None


def _read_be(path: str) -> Optional[int]:
    try:
        with open(path, "rb") as f:
            return int.from_bytes(f.read(), "big")
    except OSError:
        return None


def _node_dirs(node_root: str) -> Dict[int, Path]:
    try:
        entries = list(Path(node_root).iterdir())
    except OSError:
        return {}
    return {int(m.group(1)): e for e in entries if (m := _NODE_DIR.match(e.name))}


def _online_nodes(paths: HostPaths, physical_of: Dict[int, int]) -> Dict[int, int]:
    """Physical ID to node for the CPUs the host runs."""
    nodes: Dict[int, int] = {}
    for node, entry in sorted(_node_dirs(paths.node_root).items()):
        try:
            cpulist = (entry / "cpulist").read_text(encoding="utf-8")
        except OSError:
            continue
        for cpu in _parse_cpulist(cpulist):
            if cpu in physical_of:
                nodes[physical_of[cpu]] = node
    return nodes


def _online_siblings(paths: HostPaths, physical_of: Dict[int, int]) -> List[List[int]]:
    """SMT sibling sets, as physical IDs, of the CPUs the host runs."""
    sets = []
    for cpu in physical_of:
        path = os.path.join(paths.cpu_root, f"cpu{cpu}", "topology", "thread_siblings_list")
        try:
            with open(path, "r", encoding="utf-8") as f:
                siblings = _parse_cpulist(f.read())
        except OSError:
            continue
        sets.append(sorted(physical_of[s] for s in siblings if s in physical_of))
    return sets


def _cpuid(dev: str, leaf: int, subleaf: int) -> Optional[Tuple[int, int, int, int]]:
    """eax, ebx, ecx, edx of a CPUID leaf through the cpuid driver, or None."""
    try:
        fd = os.open(dev, os.O_RDONLY)
    except OSError:
        return None
    try:
        data = os.pread(fd, 16, (subleaf << 32) | leaf)
    except OSError:
        return None
    finally:
        os.close(fd)
    return struct.unpack("<IIII", data) if len(data) == 16 else None


def _cpuid_smt_shift(dev: str) -> Optional[int]:
    """Width of the SMT field of an APIC ID, from CPUID leaf 0x1F or 0xB."""
    top = _cpuid(dev, 0, 0)
    if top is None:
        return None
    regs = _cpuid(dev, 0x1F if top[0] >= 0x1F else 0xB, 0)
    if regs is None or (regs[2] >> 8) & 0xFF != CPUID_LEVEL_SMT:
        return None
    return regs[0] & 0x1F


def _sibling_shift(siblings: List[List[int]]) -> Optional[int]:
    """Width of the low ID bits that tell threads of a core apart, as online cores show it."""
    widths = [(s[0] ^ other).bit_length() for s in siblings if len(s) > 1 for other in s[1:]]
    return max(widths) if widths else None


def _cpuinfo_smt_shift(cpuinfo_path: str) -> Optional[int]:
    """Width of the SMT field from the threads per core /proc/cpuinfo reports on x86."""
    fields: Dict[str, int] = {}
    try:
        with open(cpuinfo_path, "r", encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.partition(":")
                key = key.strip()
                if sep and key in ("siblings", "cpu cores") and key not in fields:
                    number = _int_or_none(value.strip())
                    if number:
                        fields[key] = number
    except OSError:
        return None
    if len(fields) < 2:
        return None
    return (fields["siblings"] // fields["cpu cores"] - 1).bit_length()


def _x86_smt_shift(paths: HostPaths, siblings: List[List[int]]) -> Optional[int]:
    # A host that pooled one thread of every core shows no sibling pair, but
    # still reports how many threads a core has.
    shift = _sibling_shift(siblings)
    if shift is None:
        shift = _cpuinfo_smt_shift(paths.cpuinfo)
    if shift is None:
        shift = _cpuid_smt_shift(paths.cpuid_dev)
    return shift


def _memory_block_nodes(paths: HostPaths) -> List[Tuple[int, int]]:
    """(block start address, node) for the memory blocks the host has."""
    block_size = _read_int(os.path.join(paths.memory_root, "block_size_bytes"), 16)
    if not block_size:
        return []
    blocks = []
    for node, entry in _node_dirs(paths.node_root).items():
        for child in entry.iterdir():
            if (m := _MEMORY_DIR.match(child.name)):
                blocks.append((int(m.group(1)) * block_size, node))
    return blocks


def _domain_nodes(srat: SratInfo, online: Dict[int, int], paths: HostPaths) -> Dict[int, int]:
    """Proximity domain to Linux node, through an online CPU or else through memory."""
    domain_node: Dict[int, int] = {}
    for cpu, node in online.items():
        if cpu in srat.cpu_domains:
            domain_node.setdefault(srat.cpu_domains[cpu], node)
    unresolved = set(srat.cpu_domains.values()) - set(domain_node)
    if unresolved:
        blocks = _memory_block_nodes(paths)
        for base, size, domain in srat.memory:
            if domain in unresolved:
                for start, node in blocks:
                    if base <= start < base + size:
                        domain_node.setdefault(domain, node)
    return domain_node


def _acpi_topology(paths: HostPaths, physical_of: Dict[int, int], online: Dict[int, int]) -> _TopologyParts:
    nodes = dict(online)
    srat = read_srat(paths.srat, paths.madt)
    if srat:
        domain_node = _domain_nodes(srat, online, paths)
        for cpu, domain in srat.cpu_domains.items():
            if domain in domain_node:
                nodes.setdefault(cpu, domain_node[domain])

    siblings = _online_siblings(paths, physical_of)
    if logical_to_apic(paths.cpuinfo):
        shift = _x86_smt_shift(paths, siblings)
    else:
        # The MADT keeps the MPIDR's MT bit zero, so only the online cores tell.
        shift = _sibling_shift(siblings)
    return "acpi", nodes, lambda cpu: cpu >> (shift or 0), shift is not None


def _devicetree_topology(paths: HostPaths, online: Dict[int, int]) -> _TopologyParts:
    cpus_dir = os.path.join(paths.dt_root, "cpus")
    nodes = dict(online)
    by_phandle: Dict[int, int] = {}
    for entry in os.listdir(cpus_dir):
        if not entry.startswith("cpu@"):
            continue
        cpu_dir = os.path.join(cpus_dir, entry)
        reg = _read_be(os.path.join(cpu_dir, "reg"))
        if reg is None:
            continue
        node = _read_be(os.path.join(cpu_dir, "numa-node-id"))
        if node is not None:
            nodes[reg] = node
        phandle = _read_be(os.path.join(cpu_dir, "phandle"))
        if phandle is not None:
            by_phandle[phandle] = reg

    core_of: Dict[int, int] = {}
    cpu_map = os.path.join(cpus_dir, "cpu-map")
    for parent, dirs, _ in os.walk(cpu_map):
        threads = [by_phandle.get(_read_be(os.path.join(parent, d, "cpu"))) for d in dirs
                   if _THREAD_DIR.match(d)]
        threads = [t for t in threads if t is not None]
        if _CORE_DIR.match(os.path.basename(parent)) and threads:
            for thread in threads:
                core_of[thread] = min(threads)
    return "devicetree", nodes, lambda cpu: core_of.get(cpu, cpu), os.path.isdir(cpu_map)


def _sysfs_topology(paths: HostPaths, physical_of: Dict[int, int], online: Dict[int, int]) -> _TopologyParts:
    siblings = _online_siblings(paths, physical_of)
    core_of = {cpu: s[0] for s in siblings if s for cpu in s}
    return "sysfs", online, lambda cpu: core_of.get(cpu, cpu), bool(siblings)


def read_topology(paths: HostPaths = HostPaths()) -> Topology:
    """
    Learn the NUMA node and SMT core of every CPU, pooled or not.

    The host forgets a CPU it gave to the pool, so its firmware tables are
    read: the ACPI SRAT and MADT, or else the firmware device tree. Sysfs
    only covers the CPUs the host runs, and is the last resort.
    """
    physical_of = logical_to_physical(paths.cpuinfo, paths.cpu_root, paths.madt)
    online = _online_nodes(paths, physical_of)
    if os.path.exists(paths.madt):
        source, nodes, core_of, smt_known = _acpi_topology(paths, physical_of, online)
    elif os.path.isdir(os.path.join(paths.dt_root, "cpus")):
        source, nodes, core_of, smt_known = _devicetree_topology(paths, online)
    else:
        source, nodes, core_of, smt_known = _sysfs_topology(paths, physical_of, online)

    # One node: whatever the firmware does not place cannot be anywhere else.
    node_dirs = _node_dirs(paths.node_root)
    default_node = next(iter(node_dirs)) if len(node_dirs) == 1 else None
    return Topology(source, nodes, core_of, smt_known, default_node)


def cpu_numa_nodes(paths: HostPaths = HostPaths()) -> Dict[int, int]:
    """
    Map physical CPU id to NUMA node for every CPU the topology places.

    Args:
        paths: Where to read the host and firmware description from

    Returns:
        Mapping of physical CPU id to NUMA node, empty if the topology is unreadable
    """
    return read_topology(paths).placed()


def node_for_cpus(apic_ids: Iterable[int], mapping: Dict[int, int]) -> Optional[int]:
    """
    Pick the NUMA node these CPUs belong to.

    A request has to name one node, so CPUs spread over several follow the
    lowest APIC id rather than leaving the choice to the kernel.

    Args:
        apic_ids: APIC ids of the requested CPUs
        mapping: APIC id to NUMA node mapping from cpu_numa_nodes()

    Returns:
        The chosen node, or None if no requested CPU has a known node
    """
    known = sorted(apic for apic in apic_ids if apic in mapping)
    if not known:
        return None
    nodes = {mapping[apic] for apic in known}
    if len(nodes) == 1:
        return nodes.pop()
    return mapping[known[0]]

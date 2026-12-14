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
from typing import Dict, Iterable, List, Optional, Tuple

NODE_ROOT = "/sys/devices/system/node"
CPUINFO = "/proc/cpuinfo"
CPU_ROOT = "/sys/devices/system/cpu"
MADT = "/sys/firmware/acpi/tables/APIC"
SRAT = "/sys/firmware/acpi/tables/SRAT"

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

_NODE_DIR = re.compile(r"^node(\d+)$")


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


def cpu_numa_nodes(
    node_root: str = NODE_ROOT,
    cpuinfo_path: str = CPUINFO,
    cpu_root: str = CPU_ROOT,
    madt_path: str = MADT,
) -> Dict[int, int]:
    """
    Map physical CPU id to NUMA node for every CPU the host still reports.

    Args:
        node_root: Path to read instead of /sys/devices/system/node
        cpuinfo_path: Path to read instead of /proc/cpuinfo
        cpu_root: Path to read instead of /sys/devices/system/cpu
        madt_path: Path to read instead of /sys/firmware/acpi/tables/APIC

    Returns:
        Mapping of physical CPU id to NUMA node, empty if the topology is unreadable
    """
    apic_of = logical_to_physical(cpuinfo_path, cpu_root, madt_path)
    if not apic_of:
        return {}

    try:
        entries = sorted(Path(node_root).iterdir())
    except OSError:
        return {}

    nodes: Dict[int, int] = {}
    for entry in entries:
        match = _NODE_DIR.match(entry.name)
        if not match:
            continue
        try:
            cpulist = (entry / "cpulist").read_text(encoding="utf-8")
        except OSError:
            continue
        for cpu in _parse_cpulist(cpulist):
            apic = apic_of.get(cpu)
            if apic is not None:
                nodes[apic] = int(match.group(1))
    return nodes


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

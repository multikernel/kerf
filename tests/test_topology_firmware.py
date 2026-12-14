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

"""Reading the topology of every CPU out of the firmware tables."""

import dataclasses
import struct

from kerf import topology
from kerf.topology import HostPaths, SratInfo, read_srat, read_topology


def _flags(enabled):
    return 1 if enabled else 0


def _apic(apic, domain, enabled=True):
    entry = bytearray(16)
    entry[0], entry[1] = 0, 16
    entry[2] = domain & 0xFF
    entry[3] = apic
    struct.pack_into("<I", entry, 4, _flags(enabled))
    entry[9:12] = ((domain >> 8) & 0xFFFFFF).to_bytes(3, "little")
    return bytes(entry)


def _x2apic(apic, domain, enabled=True):
    return struct.pack("<BBHIII8x", 2, 24, 0, domain, apic, _flags(enabled))


def _gicc(uid, domain, enabled=True):
    return struct.pack("<BBIII4x", 3, 18, domain, uid, _flags(enabled))


def _mem(base, size, domain, enabled=True):
    return struct.pack("<BBI2xQQ4xI8x", 1, 40, domain, base, size, _flags(enabled))


def _srat(tmp_path, *entries):
    table = bytearray(48)
    table[0:4] = b"SRAT"
    path = tmp_path / "SRAT"
    path.write_bytes(bytes(table) + b"".join(entries))
    return str(path)


def _madt(tmp_path, gicc):
    """gicc: list of (uid, mpidr)"""
    table = bytearray(44)
    table[0:4] = b"APIC"
    for uid, mpidr in gicc:
        entry = bytearray(80)
        entry[0], entry[1] = 0x0B, 80
        entry[8:12] = uid.to_bytes(4, "little")
        entry[12:16] = (1).to_bytes(4, "little")
        entry[68:76] = mpidr.to_bytes(8, "little")
        table += entry
    path = tmp_path / "APIC"
    path.write_bytes(bytes(table))
    return str(path)


def test_srat_maps_apic_ids_to_domains(tmp_path):
    srat = _srat(tmp_path, _apic(0, 0), _apic(2, 0), _apic(4, 1))

    assert read_srat(srat, "").cpu_domains == {0: 0, 2: 0, 4: 1}


def test_srat_reads_the_high_domain_bytes_of_an_apic_entry(tmp_path):
    srat = _srat(tmp_path, _apic(1, 0x010203))

    assert read_srat(srat, "").cpu_domains == {1: 0x010203}


def test_srat_maps_x2apic_ids(tmp_path):
    srat = _srat(tmp_path, _x2apic(300, 2))

    assert read_srat(srat, "").cpu_domains == {300: 2}


def test_srat_skips_disabled_entries(tmp_path):
    srat = _srat(tmp_path, _apic(0, 0), _apic(6, 1, enabled=False), _mem(0, 1 << 30, 1, enabled=False))

    info = read_srat(srat, "")
    assert info.cpu_domains == {0: 0}
    assert not info.memory


def test_srat_maps_gicc_uids_through_the_madt(tmp_path):
    madt = _madt(tmp_path, [(5, 0x10100)])
    srat = _srat(tmp_path, _gicc(5, 1))

    assert read_srat(srat, madt).cpu_domains == {0x10100: 1}


def test_srat_lists_memory_ranges_by_domain(tmp_path):
    srat = _srat(tmp_path, _mem(0x100000000, 0x40000000, 1))

    assert read_srat(srat, "") == SratInfo(cpu_domains={}, memory=[(0x100000000, 0x40000000, 1)])


def test_missing_srat_is_none(tmp_path):
    assert read_srat(str(tmp_path / "none"), "") is None


def _paths(tmp_path, **files):
    """HostPaths with every file missing unless a test supplies it."""
    missing = str(tmp_path / "missing")
    fields = {field.name: missing for field in dataclasses.fields(HostPaths)}
    fields.update(files)
    return HostPaths(**fields)


def _online(tmp_path, apic_of, nodes, siblings):
    """
    The sysfs and /proc/cpuinfo view of the CPUs the host runs.

    apic_of: logical -> APIC ID; nodes: node -> cpulist; siblings: logical -> cpulist
    """
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text(
        "\n".join(f"processor\t: {cpu}\napicid\t\t: {apic}\n" for cpu, apic in sorted(apic_of.items())),
        encoding="utf-8",
    )
    node_root = tmp_path / "node"
    for node, cpulist in nodes.items():
        (node_root / f"node{node}").mkdir(parents=True)
        (node_root / f"node{node}" / "cpulist").write_text(cpulist + "\n", encoding="utf-8")
    cpu_root = tmp_path / "cpu"
    for cpu, cpulist in siblings.items():
        (cpu_root / f"cpu{cpu}" / "topology").mkdir(parents=True)
        (cpu_root / f"cpu{cpu}" / "topology" / "thread_siblings_list").write_text(cpulist + "\n", encoding="utf-8")
    return {"cpuinfo": str(cpuinfo), "node_root": str(node_root), "cpu_root": str(cpu_root)}


def _x86_two_nodes(tmp_path, *extra):
    """Node 0 runs APIC 0-3 as two cores of two threads; node 1 (APIC 8-11) is pooled."""
    online = _online(tmp_path, {0: 0, 1: 1, 2: 2, 3: 3}, {0: "0-3", 1: ""}, {0: "0-1", 1: "0-1", 2: "2-3", 3: "2-3"})
    madt = _madt(tmp_path, [])
    srat = _srat(tmp_path, *[_apic(a, 0) for a in range(4)], *[_apic(a, 1) for a in range(8, 12)], *extra)
    return _paths(tmp_path, madt=madt, srat=srat, **online)


def _memory_blocks(tmp_path, node, blocks, block_size):
    memory_root = tmp_path / "memory"
    memory_root.mkdir(exist_ok=True)
    (memory_root / "block_size_bytes").write_text(f"{block_size:x}\n", encoding="utf-8")
    for block in blocks:
        (tmp_path / "node" / f"node{node}" / f"memory{block}").mkdir()
    return str(memory_root)


def test_pooled_cpu_keeps_its_srat_node(tmp_path):
    online = _online(tmp_path, {0: 0, 1: 2}, {0: "0-1"}, {})
    srat = _srat(tmp_path, _apic(0, 0), _apic(2, 0), _apic(4, 0))
    paths = _paths(tmp_path, madt=_madt(tmp_path, []), srat=srat, **online)

    assert read_topology(paths).node(4) == 0


def test_fully_pooled_domain_resolves_through_memory(tmp_path):
    paths = _x86_two_nodes(tmp_path, _mem(0x100000000, 0x40000000, 1))
    memory_root = _memory_blocks(tmp_path, 1, [32], 0x8000000)
    paths = HostPaths(**{**paths.__dict__, "memory_root": memory_root})

    assert read_topology(paths).node(8) == 1


def test_unmatched_domain_has_no_node(tmp_path):
    topo = read_topology(_x86_two_nodes(tmp_path))

    assert topo.node(8) is None
    assert topo.node(0) == 0


def test_single_node_host_places_every_cpu_there(tmp_path):
    online = _online(tmp_path, {0: 0, 1: 1}, {0: "0-1"}, {})

    assert read_topology(_paths(tmp_path, madt=_madt(tmp_path, []), **online)).node(6) == 0


def test_x86_siblings_share_a_core_beyond_the_online_ones(tmp_path):
    topo = read_topology(_x86_two_nodes(tmp_path))

    assert topo.core(8) == topo.core(9) != topo.core(10)
    assert topo.smt_known


def test_x86_without_visible_smt_reads_cpuid(tmp_path, monkeypatch):
    online = _online(tmp_path, {0: 0, 1: 2}, {0: "0-1"}, {0: "0", 1: "1"})
    answers = {(0, 0): (0xD, 0, 0, 0), (0xB, 0): (1, 0, 0x100, 0)}
    monkeypatch.setattr(topology, "_cpuid", lambda _dev, leaf, subleaf: answers.get((leaf, subleaf)))
    topo = read_topology(_paths(tmp_path, madt=_madt(tmp_path, []), **online))

    assert topo.core(2) == topo.core(3) != topo.core(4)
    assert topo.smt_known


def test_unknown_smt_makes_every_cpu_its_own_core(tmp_path, monkeypatch):
    online = _online(tmp_path, {0: 0, 1: 2}, {0: "0-1"}, {0: "0", 1: "1"})
    monkeypatch.setattr(topology, "_cpuid", lambda _dev, _leaf, _subleaf: None)
    topo = read_topology(_paths(tmp_path, madt=_madt(tmp_path, []), **online))

    assert topo.core(2) != topo.core(3)
    assert not topo.smt_known


def _arm64_online(tmp_path, uid_siblings):
    """Online arm64 CPUs on an ACPI host: logical -> (ACPI UID, sibling cpulist)."""
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text("".join(f"processor\t: {cpu}\nBogoMIPS\t: 50.00\n\n" for cpu in uid_siblings),
                       encoding="utf-8")
    cpu_root = tmp_path / "cpu"
    for cpu, (uid, siblings) in uid_siblings.items():
        (cpu_root / f"cpu{cpu}" / "firmware_node").mkdir(parents=True)
        (cpu_root / f"cpu{cpu}" / "firmware_node" / "uid").write_text(f"{uid}\n", encoding="utf-8")
        (cpu_root / f"cpu{cpu}" / "topology").mkdir()
        (cpu_root / f"cpu{cpu}" / "topology" / "thread_siblings_list").write_text(siblings + "\n", encoding="utf-8")
    return {"cpuinfo": str(cpuinfo), "cpu_root": str(cpu_root)}


def test_arm64_siblings_follow_the_online_cores(tmp_path):
    madt = _madt(tmp_path, [(0, 0x10000), (1, 0x10001), (2, 0x10100), (3, 0x10101)])
    online = _arm64_online(tmp_path, {0: (0, "0-1"), 1: (1, "0-1")})
    topo = read_topology(_paths(tmp_path, madt=madt, **online))

    assert topo.smt_known
    assert topo.core(0x10100) == topo.core(0x10101) != topo.core(0x10000)


def test_arm64_without_visible_smt_is_unknown(tmp_path):
    madt = _madt(tmp_path, [(0, 0x100), (1, 0x101)])
    online = _arm64_online(tmp_path, {0: (0, "0"), 1: (1, "1")})
    topo = read_topology(_paths(tmp_path, madt=madt, **online))

    assert topo.core(0x100) != topo.core(0x101)
    assert not topo.smt_known


def test_x86_ignores_the_thread_counts_of_cpuinfo(tmp_path, monkeypatch):
    online = _online(tmp_path, {0: 0}, {0: "0"}, {0: "0"})
    with open(online["cpuinfo"], "a", encoding="utf-8") as f:
        f.write("siblings\t: 1\ncpu cores\t: 1\n")
    answers = {(0, 0): (0xD, 0, 0, 0), (0xB, 0): (1, 0, 0x100, 0)}
    monkeypatch.setattr(topology, "_cpuid", lambda _dev, leaf, subleaf: answers.get((leaf, subleaf)))
    topo = read_topology(_paths(tmp_path, madt=_madt(tmp_path, []), **online))

    assert topo.core(2) == topo.core(3) != topo.core(4)


def test_x86_reads_the_thread_shift_from_debugfs(tmp_path, monkeypatch):
    online = _online(tmp_path, {0: 0}, {0: "0"}, {0: "0"})
    domains = tmp_path / "domains"
    domains.write_text("domain: Thread     shift: 1 dom_size:     2 max_threads:     2\n"
                       "domain: Core       shift: 3 dom_size:     4 max_threads:     8\n", encoding="utf-8")
    monkeypatch.setattr(topology, "_cpuid", lambda _dev, _leaf, _subleaf: None)
    topo = read_topology(_paths(tmp_path, madt=_madt(tmp_path, []), x86_topo=str(domains), **online))

    assert topo.smt_known
    assert topo.core(2) == topo.core(3) != topo.core(4)


def _dt_cpu(cpus, reg, node, phandle):
    cpu = cpus / f"cpu@{reg:x}"
    cpu.mkdir(parents=True)
    (cpu / "reg").write_bytes(reg.to_bytes(4, "big"))
    (cpu / "numa-node-id").write_bytes(node.to_bytes(4, "big"))
    (cpu / "phandle").write_bytes(phandle.to_bytes(4, "big"))


def _dt_leaf(cpus, path, phandle):
    leaf = cpus / "cpu-map" / path
    leaf.mkdir(parents=True)
    (leaf / "cpu").write_bytes(phandle.to_bytes(4, "big"))


def test_devicetree_reads_node_and_cpu_map(tmp_path):
    cpus = tmp_path / "dt" / "cpus"
    for reg, node in enumerate([0, 0, 1, 1]):
        _dt_cpu(cpus, reg, node, reg + 1)
    _dt_leaf(cpus, "socket0/core0/thread0", 1)
    _dt_leaf(cpus, "socket0/core0/thread1", 2)
    _dt_leaf(cpus, "socket0/core1/thread0", 3)
    _dt_leaf(cpus, "socket1/core0", 4)
    topo = read_topology(_paths(tmp_path, dt_root=str(tmp_path / "dt")))

    assert topo.source == "devicetree"
    assert topo.node(3) == 1
    assert topo.core(0) == topo.core(1)
    assert topo.core(2) != topo.core(0)
    assert topo.core(3) != topo.core(2)


def test_cores_groups_by_lowest_member(tmp_path):
    topo = read_topology(_x86_two_nodes(tmp_path))

    assert topo.cores([11, 9, 8]) == {8: [8, 9], 11: [11]}


def test_no_firmware_falls_back_to_sysfs(tmp_path):
    online = _online(tmp_path, {0: 0, 1: 1}, {0: "0", 1: "1"}, {0: "0-1", 1: "0-1"})
    topo = read_topology(_paths(tmp_path, **online))

    assert topo.source == "sysfs"
    assert topo.node(1) == 1
    assert topo.node(5) is None
    assert topo.core(0) == topo.core(1)

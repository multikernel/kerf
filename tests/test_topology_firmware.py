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

import struct

from kerf.topology import SratInfo, read_srat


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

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
Tests for how physical CPU IDs are read from --cpus and written back.
"""

import pytest

from kerf import resources
from kerf.create.main import expand_cpu_ranges, parse_cpu_id, parse_cpu_ranges
from kerf.exceptions import ResourceError
from kerf.init import main as init
from kerf.models import CPUAllocation, GlobalDeviceTree, HardwareInventory, MemoryAllocation
from kerf.show.main import display_baseline_info
from kerf.topology import format_cpu_ids

SPARSE = {0x0, 0x1, 0x100, 0x101, 0x200, 0x201}


def _tree(available):
    cpus = CPUAllocation(total=len(SPARSE), host_reserved=[0x0], available=list(available))
    memory = MemoryAllocation(total_bytes=0, host_reserved_bytes=0)
    hardware = HardwareInventory(cpus=cpus, memory=memory, devices={})
    return GlobalDeviceTree(hardware=hardware, instances={}, device_references={})


@pytest.fixture(name="arm64")
def _arm64(monkeypatch):
    monkeypatch.setattr("platform.machine", lambda: "aarch64")


@pytest.fixture(name="sparse_host")
def _sparse_host(monkeypatch):
    monkeypatch.setattr(init, "get_valid_apic_ids_from_system", lambda: set(SPARSE))
    monkeypatch.setattr(init, "get_boot_cpu_from_system", lambda: 0x0)


@pytest.mark.parametrize("text, cpu", [("128", 128), ("0x100", 256), ("0X1a0100", 0x1A0100), (" 7 ", 7)])
def test_a_cpu_id_is_decimal_or_hex(text, cpu):
    assert parse_cpu_id(text) == cpu


@pytest.mark.parametrize("text", ["", "x100", "0x", "1a", "0x1g"])
def test_a_malformed_cpu_id_is_rejected(text):
    with pytest.raises(ValueError):
        parse_cpu_id(text)


def test_a_spec_is_parsed_into_its_ranges():
    assert parse_cpu_ranges("0x100-0x103, 8,4-7") == [(0x100, 0x103), (8, 8), (4, 7)]


@pytest.mark.parametrize("spec", ["7-4", "0x101-0x100", "4-", "4,,5", "4-5-6", "cpu4"])
def test_a_malformed_spec_is_rejected(spec):
    with pytest.raises(ValueError):
        parse_cpu_ranges(spec)


def test_a_range_takes_the_cpus_that_exist_in_it():
    assert expand_cpu_ranges([(0x1, 0x200)], SPARSE) == [0x1, 0x100, 0x101, 0x200]


def test_a_range_of_consecutive_ids_is_every_one_of_them():
    assert expand_cpu_ranges([(4, 7), (9, 9)], range(16)) == [4, 5, 6, 7, 9]


def test_the_ends_of_a_range_are_kept_for_validation_to_name():
    assert expand_cpu_ranges([(0x100, 0x103)], SPARSE) == [0x100, 0x101, 0x103]


@pytest.mark.usefixtures("sparse_host")
def test_init_takes_a_hex_range_of_sparse_ids():
    tree = init.build_baseline_from_cmdline("0x100-0x201", memory="none")

    assert tree.hardware.cpus.available == [0x100, 0x101, 0x200, 0x201]
    assert tree.hardware.cpus.host_reserved == [0x0, 0x1]


@pytest.mark.usefixtures("sparse_host", "arm64")
def test_init_names_a_wrong_mpidr_in_hex():
    with pytest.raises(ValueError, match=r"Invalid MPIDR\(s\) specified: \[0x103\]\. "
                                         r"Valid MPIDRs on this system: \[0x0, 0x1, 0x100,"):
        init.build_baseline_from_cmdline("0x100-0x103", memory="none")


@pytest.mark.usefixtures("arm64")
def test_mpidr_lists_are_written_in_hex():
    assert format_cpu_ids([0x0, 0x100]) == "[0x0, 0x100]"


def test_other_id_lists_are_written_as_before(monkeypatch):
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    assert format_cpu_ids([4, 128]) == str([4, 128])


@pytest.mark.usefixtures("arm64")
def test_show_writes_mpidrs_in_hex(capsys):
    display_baseline_info(_tree([0x100, 0x101]))

    assert "Available:       2 cpus: [0x100, 0x101]" in capsys.readouterr().out


@pytest.mark.usefixtures("arm64")
def test_a_cpu_outside_the_pool_is_named_in_hex():
    with pytest.raises(ResourceError, match=r"Invalid MPIDRs requested: \[0x200\]\. "
                                            r"Available MPIDRs: \[0x100, 0x101\]"):
        resources.validate_cpu_allocation(_tree([0x100, 0x101]), [0x200])


def test_known_cpus_are_the_hosts_and_the_pools(monkeypatch):
    monkeypatch.setattr(resources, "logical_to_physical", lambda: {0: 0x0, 1: 0x1})

    assert resources.known_cpu_ids(_tree([0x100, 0x101])) == {0x0, 0x1, 0x100, 0x101}

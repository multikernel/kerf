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

"""kerf init warning about a core split between the host and the pool."""

import pytest

from kerf.init import main
from kerf.topology import Topology


@pytest.fixture(autouse=True)
def _two_threads_a_core(monkeypatch):
    monkeypatch.setattr(main, "get_valid_apic_ids_from_system", lambda: set(range(8)))
    monkeypatch.setattr(main, "read_topology", lambda: Topology("acpi", {}, lambda cpu: cpu >> 1, True))


def test_init_warns_for_a_core_split_with_the_host(capsys):
    main.build_baseline_from_cmdline("3-7", memory="none")

    assert "APIC ID 3 shares a core with host APIC ID 2" in capsys.readouterr().err


def test_init_is_quiet_about_whole_cores(capsys):
    main.build_baseline_from_cmdline("4-7", memory="none")

    assert "shares a core" not in capsys.readouterr().err

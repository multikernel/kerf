# Copyright 2026 Multikernel Technologies, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""List the CPUs of the machine by the physical IDs kerf names them by."""

from dataclasses import dataclass
from typing import Dict, List, Optional

import click

from ..baseline import BaselineManager
from ..exceptions import KernelInterfaceError, ParseError
from ..init.main import list_instance_names, pool_is_live, read_current_pool
from ..models import GlobalDeviceTree
from ..runtime import DeviceTreeManager
from ..topology import cpu_id_name, format_cpu_id, logical_to_physical, read_topology

UNKNOWN = "-"


@dataclass(frozen=True)
class CpuRow:
    """One CPU of the machine, as kerf cpus lists it."""

    physical: int
    logical: Optional[int]
    node: Optional[int]
    kind: Optional[int]
    state: str
    core: Optional[int] = None


def instance_cpus() -> Dict[int, str]:
    """Map each CPU an instance holds to the name of that instance."""
    manager = DeviceTreeManager()
    owners: Dict[int, str] = {}
    for name in list_instance_names():
        try:
            instance = manager.read_instance(name)
        except (KernelInterfaceError, ParseError):
            continue
        for cpu in instance.resources.cpus:
            owners[cpu] = name
    return owners


def cpu_rows(
    physical_of: Dict[int, int],
    nodes: Dict[int, int],
    pool: Optional[GlobalDeviceTree],
    owners: Dict[int, str],
    cores: Optional[Dict[int, int]] = None,
) -> List[CpuRow]:
    """
    Describe every CPU the host or the pool knows of.

    Args:
        physical_of: Logical CPU number to physical ID, as the host reports it
        nodes: Physical ID to NUMA node
        pool: The live pool, or None if there is none
        owners: Physical ID to the instance that holds the CPU
        cores: Physical ID to the lowest physical ID of its SMT core, where known

    Returns:
        One row per CPU: the host's in logical order, then the pool CPUs
        the host no longer reports
    """
    logical_of = {physical: logical for logical, physical in physical_of.items()}
    boot_cpu = physical_of.get(0)
    pool_cpus = pool.hardware.cpus if pool else None
    in_pool = set(pool_cpus.available) | set(pool_cpus.unclaimed) if pool_cpus else set()
    unclaimed = set(pool_cpus.unclaimed) if pool_cpus else set()
    kinds = pool_cpus.kinds if pool_cpus else {}

    def state(cpu: int) -> str:
        if cpu in owners:
            return owners[cpu]
        if cpu in unclaimed:
            return "pool (unclaimed)"
        if cpu in in_pool:
            return "pool"
        return "host (boot)" if cpu == boot_cpu else "host"

    # A pool CPU without a logical number sorts behind the ones that have one.
    def position(cpu: int):
        return (cpu not in logical_of, logical_of.get(cpu, cpu))

    return [
        CpuRow(
            physical=cpu,
            logical=logical_of.get(cpu),
            node=nodes.get(cpu),
            kind=kinds.get(cpu),
            state=state(cpu),
            core=(cores or {}).get(cpu),
        )
        for cpu in sorted(set(logical_of) | in_pool, key=position)
    ]


def render(rows: List[CpuRow]) -> str:
    """Lay the rows out as a table, with CORE where SMT is known and KIND where CPUs differ."""
    def cell(value: Optional[int]) -> str:
        return UNKNOWN if value is None else str(value)

    with_kinds = any(row.kind is not None for row in rows)
    with_cores = any(row.core is not None for row in rows)
    table = [["CPU", cpu_id_name().upper(), "NODE"] + (["CORE"] if with_cores else [])
             + (["KIND"] if with_kinds else []) + ["STATE"]]
    for row in rows:
        table.append(
            [cell(row.logical), format_cpu_id(row.physical), cell(row.node)]
            + ([format_cpu_id(row.core) if row.core is not None else UNKNOWN] if with_cores else [])
            + ([cell(row.kind)] if with_kinds else [])
            + [row.state]
        )

    widths = [max(len(line[column]) for line in table) for column in range(len(table[0]))]
    return "\n".join(
        "  ".join(text.ljust(width) for text, width in zip(line, widths)).rstrip()
        for line in table
    )


@click.command(name="cpus")
def cpus():
    """
    List the CPUs of this machine and the physical IDs that name them.

    --cpus takes physical CPU IDs, the APIC ID on x86 or the MPIDR on
    arm64, which are the same in every kernel on the machine. This lists
    them next to the logical CPU numbers of the host, with the NUMA node
    of each CPU, its SMT core (named by its lowest physical ID) where the
    firmware tells, and who holds it: the host, the pool, or an instance.

    A CPU the host gave away has no logical number left to show, which
    reads as "-"; its node and core come from the firmware tables.

    Examples:

        \b
        kerf cpus
    """
    pool = read_current_pool(BaselineManager())
    if not pool_is_live(pool):
        pool = None

    physical_of = logical_to_physical()
    known = set(physical_of.values())
    if pool:
        known |= set(pool.hardware.cpus.available) | set(pool.hardware.cpus.unclaimed)
    topo = read_topology()
    nodes = {cpu: node for cpu in known if (node := topo.node(cpu)) is not None}
    cores = {cpu: key for key, members in topo.cores(known).items() for cpu in members} if topo.smt_known else None
    rows = cpu_rows(physical_of, nodes, pool, instance_cpus() if pool else {}, cores)
    if not rows:
        raise click.ClickException(
            "Could not read the physical CPU IDs (APIC ids from /proc/cpuinfo, "
            "or MPIDRs from /sys/devices/system/cpu on arm64)."
        )
    click.echo(render(rows))

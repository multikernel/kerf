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
Create kernel instance command.

This command creates a new kernel instance with specified resource allocations.
Resources are validated against the baseline and existing instances before
creating an overlay and applying it to the kernel.
"""

import copy
import sys
import traceback
from pathlib import Path
from typing import Iterable, List, Optional, Tuple
import click

from ..runtime import DeviceTreeManager, instance_cpus
from ..dtc.parser import DeviceTreeParser, is_dts_text
from ..dtc.overlay import virtio_addresses, virtio_nodes
from ..models import Instance, InstanceResources
from ..vnet import Vnet, VnetError
from ..resources import (
    validate_cpu_allocation,
    get_available_cpus,
    free_bytes_by_node,
    known_cpu_ids,
)
from ..placement import SMT_UNKNOWN, cpu_list_warnings, cpu_owners, node_of_cpus, pick_cores
from ..exceptions import ValidationError, KernelInterfaceError, ResourceError, ParseError
from ..topology import cpu_id_name, format_cpu_id, format_cpu_ids, read_topology


def parse_cpu_id(text: str) -> int:
    """Parse one physical CPU ID, decimal or 0x-prefixed hex."""
    text = text.strip()
    if text.lower().startswith("0x"):
        return int(text, 16)
    return int(text)


def parse_cpu_ranges(cpu_spec: str) -> List[Tuple[int, int]]:
    """
    Parse a CPU specification into the ranges it spells.

    Supports formats:
    - "4" or "0x100" (single CPU ID)
    - "4-7" or "0x100-0x103" (range of CPUs)
    - "4,5,6,7" (comma-separated list)
    - "4-7,10-12" (mixed ranges and lists)

    Args:
        cpu_spec: CPU specification string

    Returns:
        (first, last) per entry, a single CPU being a range of one

    Raises:
        ValueError: If specification is invalid
    """
    ranges = []
    for part in cpu_spec.strip().split(","):
        part = part.strip()
        if "-" in part:
            try:
                first, last = part.split("-", 1)
                start, end = parse_cpu_id(first), parse_cpu_id(last)
                if start > end:
                    raise ValueError(f"Invalid CPU range: {start} > {end}")
            except ValueError as e:
                raise ValueError(f"Invalid CPU range format '{part}': {e}") from e
            ranges.append((start, end))
        else:
            try:
                cpu = parse_cpu_id(part)
            except ValueError as e:
                raise ValueError(f"Invalid CPU ID '{part}': {e}") from e
            ranges.append((cpu, cpu))
    return ranges


def expand_cpu_ranges(ranges: Iterable[Tuple[int, int]], known: Iterable[int]) -> List[int]:
    """
    List the CPUs that ranges of physical IDs select.

    Physical IDs are sparse, MPIDRs with gaps of whole affinity levels, so
    a range selects the CPUs that exist between its ends rather than every
    number. The ends are kept even if unknown, for validation to name them.

    Args:
        ranges: (first, last) pairs from parse_cpu_ranges()
        known: Physical IDs of the CPUs that exist

    Returns:
        The selected CPU IDs, sorted
    """
    known = set(known)
    cpus = set()
    for start, end in ranges:
        cpus.update((start, end))
        cpus.update(cpu for cpu in known if start < cpu < end)
    return sorted(cpus)


def parse_memory_spec(memory_spec: str) -> int:
    """
    Parse memory specification string into bytes.

    Supports formats:
    - "2GB" or "2gb"
    - "2048MB" or "2048mb"
    - "2097152KB" or "2097152kb"
    - "2147483648" (raw bytes)

    Args:
        memory_spec: Memory specification string

    Returns:
        Size in bytes

    Raises:
        ValueError: If specification is invalid
    """
    memory_spec = memory_spec.strip().upper()

    # Check for unit suffix
    multipliers = {
        "KB": 1024,
        "MB": 1024**2,
        "GB": 1024**3,
        "TB": 1024**4,
    }

    for unit, multiplier in multipliers.items():
        if memory_spec.endswith(unit):
            try:
                value = float(memory_spec[: -len(unit)].strip())
                return int(value * multiplier)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid memory value '{memory_spec}': " f"expected number before {unit}"
                ) from exc

    # No unit, assume bytes
    try:
        return int(memory_spec)
    except ValueError as exc:
        raise ValueError(
            f"Invalid memory specification '{memory_spec}': "
            "expected size with unit (GB/MB/KB) or bytes"
        ) from exc


def parse_device_list(device_spec: Optional[str]) -> List[str]:
    """
    Parse device specification string into list of device references.

    A reference is a name ("nvme0", "enP1s1f1"), a PCI address ("0000:4f:01.0") or a
    device node name ("pci_0000_4f_01_0") from the baseline, comma-separated.

    Args:
        device_spec: Device specification string or None

    Returns:
        List of device references (e.g., ["nvme0", "0000:09:00.0"])
    """
    if not device_spec:
        return []

    devices = [d.strip() for d in device_spec.split(",") if d.strip()]
    return devices


def dump_overlay_for_debug(
    manager: DeviceTreeManager, current, modified, instance_name: str, suffix: str = ""
) -> None:
    """
    Dump overlay DTS source to stdout for debugging when --debug is enabled.

    Args:
        manager: DeviceTreeManager instance
        current: Current device tree state
        modified: Modified device tree state
        instance_name: Name of the instance being created
        suffix: Optional suffix for display (e.g., "_dryrun")
    """
    dtbo_data = manager.overlay_gen.generate_overlay(current, modified)

    try:
        import libfdt  # pylint: disable=import-error,import-outside-toplevel

        fdt = libfdt.Fdt(dtbo_data)
        parser = DeviceTreeParser()
        parser.fdt = fdt
        # pylint: disable=protected-access
        dts_lines = parser._fdt_to_dts_recursive(0, 0)
        dts_content = "\n".join(dts_lines)

        click.echo(f"Debug: Overlay DTS source for '{instance_name}'{suffix}:")
        click.echo("─" * 70)
        click.echo(dts_content)
        click.echo("─" * 70)
    except (ImportError, AttributeError, RuntimeError) as e:
        click.echo(f"Debug: Failed to convert overlay to DTS: {e}", err=True)


def _route(instance_name: str, index: int, address: str) -> None:
    """Put one virtio-net device of the instance on the host's network."""
    dev = Vnet.netdev(instance_name, index)
    try:
        routed = Vnet().route(dev, address)
    except (VnetError, OSError, ValueError) as e:
        click.echo(f"Note: {address} is not routed to {dev}: {e}", err=True)
        return
    if not routed.nic:
        click.echo(f"  {address} routed to {dev}")
        return
    queue = f", on its receive queue {routed.queue}" if routed.queue is not None else ""
    click.echo(f"  {address} routed to {dev}, answered for on {routed.nic}{queue}")
    if not routed.forwarding:
        click.echo(f"Note: {routed.nic} does not forward, so only this host reaches "
                   f"{address}; to open it up: sysctl -w net.ipv4.conf.{routed.nic}.forwarding=1",
                   err=True)


def place_cpus(tree, cpu_ranges, cores: Optional[int], node: Optional[int],
               memory_bytes: int, warnings: List[str]) -> Tuple[List[int], Optional[int]]:
    """
    Pick the CPUs of a new instance and the NUMA node of its memory.

    Args:
        tree: The pool as it is now
        cpu_ranges: --cpus as parsed, or None when cores is given
        cores: --cores, or None
        node: --node, or None
        memory_bytes: --memory
        warnings: Collects what is wrong with a hand-picked CPU list

    Returns:
        The CPUs, and the node to ask the kernel for (None to leave it the choice)

    Raises:
        ResourceError: If the CPUs or the memory do not fit where asked
    """
    topo = read_topology()
    universe = known_cpu_ids(tree)
    free_memory = free_bytes_by_node(tree.hardware.memory.regions)
    memory_known = any(n >= 0 for n in free_memory)

    if cores is not None:
        if not topo.smt_known:
            warnings.append(SMT_UNKNOWN)
        placement = pick_cores(topo, universe, get_available_cpus(tree), tree.hardware.cpus.kinds,
                               free_memory, cores, memory_bytes, node)
        return placement.cpus, placement.node if memory_known else None

    cpu_list = expand_cpu_ranges(cpu_ranges, universe)
    if node is not None:
        off = [cpu for cpu in cpu_list if topo.node(cpu) not in (None, node)]
        if off:
            raise ResourceError(
                f"{cpu_id_name()}s {format_cpu_ids(off)} are on node {topo.node(off[0])}, not node {node}"
            )
    home = node if node is not None else node_of_cpus(topo, cpu_list)
    owners = {cpu: who for cpu, who in cpu_owners(tree, instance_cpus()).items() if cpu not in cpu_list}
    warnings.extend(cpu_list_warnings(topo, universe, cpu_list, owners, home))
    if home is None or not memory_known:
        return cpu_list, None
    if free_memory.get(home, 0) < memory_bytes:
        raise ResourceError(
            f"Node {home} has {free_memory.get(home, 0) >> 20} MB of pool memory free, "
            f"{memory_bytes >> 20} MB asked for"
        )
    return cpu_list, home


def _warn(warnings: List[str]) -> None:
    for warning in warnings:
        click.echo(f"Warning: {warning}", err=True)


def _echo_placement(resources) -> None:
    cpu_list = resources.cpus
    core_count = len(read_topology().cores(cpu_list))
    if resources.numa_node is not None:
        click.echo(f"  Node: {resources.numa_node}")
    click.echo(
        f"  CPUs: {', '.join(map(format_cpu_id, cpu_list))} "
        f"({len(cpu_list)} CPUs, {core_count} core{'' if core_count == 1 else 's'})"
    )


@click.command(context_settings={"allow_extra_args": True})
@click.pass_context
@click.argument("name", required=False)
@click.option(
    "--id", "instance_id", type=int, help="Instance ID (1-511, auto-assigned if not specified)"
)
@click.option(
    "--cpus",
    "-c",
    help='Explicit CPU allocation by physical ID, the APIC ID on x86 or the MPIDR on arm64 '
    '(e.g., "128", "128-134" for range, "128,130,132" for list, "0x100-0x103" in hex), '
    'not logical CPU numbers; "kerf cpus" lists them. A range takes the CPUs that exist in it. '
    'Mutually exclusive with --cores',
)
@click.option(
    "--cores",
    type=int,
    help="Number of whole cores to take from the pool, every thread of each, all on "
    "one NUMA node. Mutually exclusive with --cpus",
)
@click.option(
    "--node",
    type=int,
    help="NUMA node for the instance's CPUs and memory (default: the node of --cpus, "
    "or the one with the most free cores)",
)
@click.option(
    "--memory", "-m", help='Memory allocation (e.g., "2GB", "2048MB", or bytes)'
)
@click.option(
    "--devices",
    "-d",
    help='Pool devices to assign, by name, PCI address or node name '
    '(comma-separated, e.g. "nvme0,0000:09:00.0"), as listed by kerf show.',
)
@click.option(
    "--virtio",
    help="Host-served virtio devices, comma-separated: net,blk,console,fs, and rng,gpu,input,snd for a process to serve, optionally named (input:keyboard). net:ADDRESS also puts the device on the host's network at that IPv4 address",
)
@click.option(
    "--input",
    "-i",
    "input_path",
    type=click.Path(exists=True, dir_okay=False),
    help="Replay an instance dumped with 'kerf dump NAME -o FILE': its CPUs, memory "
    "size, devices and id, unless overridden by NAME or --id. Mutually exclusive "
    "with the resource options above.",
)
@click.option(
    "--static",
    is_flag=True,
    default=False,
    help="Create a static partition with no message ring to the host: it cannot be "
    "resized, lent PCI devices or shut down gracefully, only killed",
)
@click.option("--dry-run", is_flag=True, help="Validate without applying to kernel")
@click.option("--verbose", "-v", is_flag=True, help="Verbose output")
def create(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    ctx: click.Context,
    name: Optional[str],
    instance_id: Optional[int],
    cpus: Optional[str],
    cores: Optional[int],
    node: Optional[int],
    memory: str,
    devices: Optional[str],
    virtio: Optional[str],
    input_path: Optional[str],
    static: bool,
    dry_run: bool,
    verbose: bool,
):
    """
    Create a new kernel instance with specified resources.

    This command creates a new kernel instance and allocates resources to it.
    Resources are validated against the baseline (must be within available pool)
    and existing instances (no overlaps allowed).

    The instance name is a required positional argument that can appear anywhere
    after the 'create' command.

    Examples:

        \b
        # Create instance with APIC IDs 128-134 and 2GB memory (auto-assigned base)
        kerf create web-server --cpus=128-134 --memory=2GB

        \b
        # Create instance with name after options
        kerf create --cpus=128,130,132 --memory=8GB web-server

        \b
        # Create instance with devices
        kerf create compute --cpus=128-142 --memory=4GB --devices=enp9s0

        \b
        # Create instance with explicit single APIC ID
        kerf create web-server --cpus=128 --memory=2GB

        \b
        # Create instance on two whole cores of the roomiest NUMA node
        kerf create web-server --cores=2 --memory=2GB

        \b
        # Create instance on two whole cores of NUMA node 1
        kerf create web-server --cores=2 --node=1 --memory=2GB

        \b
        # Validate without applying
        kerf create web-server --cores=2 --memory=2GB --dry-run

        \b
        # Recreate an instance from 'kerf dump web-server -o web.dtb'
        kerf create --input=web.dtb
    """
    try:
        if name is None and ctx is not None:
            # Get remaining args (ones that don't match options)
            remaining_args = ctx.args
            for arg in remaining_args:
                # First non-option argument is the name
                if not arg.startswith("-") and arg:
                    name = arg
                    break

        dumped = None
        if input_path:
            given = [
                flag
                for flag, value in (
                    ("--cpus", cpus),
                    ("--cores", cores),
                    ("--memory", memory),
                    ("--devices", devices),
                )
                if value is not None
            ]
            if given:
                click.echo(
                    f"Error: --input is mutually exclusive with {', '.join(given)}; "
                    "the dump supplies those.",
                    err=True,
                )
                sys.exit(2)
            if is_dts_text(Path(input_path)):
                click.echo(f"Error: {input_path} is DTS text; only the DTB from 'kerf dump' "
                           "(without --dts) can be replayed.", err=True)
                sys.exit(2)
            try:
                dumped = DeviceTreeParser().parse_instance_dtb_from_bytes(
                    Path(input_path).read_bytes()
                )
            except ParseError as e:
                click.echo(f"Error: {input_path} is not an instance dump: {e}", err=True)
                sys.exit(2)
            name = name or dumped.name
            if instance_id is None:
                instance_id = dumped.id
            cpus = ",".join(map(str, dumped.resources.cpus))
            memory = str(dumped.resources.memory_bytes)
            devices = ",".join(dumped.resources.devices) or None

        # Validate name is provided
        if not name:
            click.echo("Error: Instance name is required", err=True)
            click.echo("\nUsage: kerf create <name> [OPTIONS]", err=True)
            click.echo("       kerf create [OPTIONS] <name>", err=True)
            sys.exit(2)

        if memory is None:
            click.echo("Error: --memory is required unless --input is given", err=True)
            sys.exit(2)

        if cpus and cores is not None:
            click.echo("Error: --cpus and --cores are mutually exclusive", err=True)
            sys.exit(2)

        if not cpus and cores is None:
            click.echo("Error: Either --cpus or --cores must be specified", err=True)
            sys.exit(2)

        if cores is not None and cores <= 0:
            click.echo(f"Error: --cores must be positive, got {cores}", err=True)
            sys.exit(2)

        if node is not None and node < 0:
            click.echo(f"Error: --node must not be negative, got {node}", err=True)
            sys.exit(2)

        cpu_ranges = None
        if cpus:
            try:
                cpu_ranges = parse_cpu_ranges(cpus)
            except ValueError as e:
                click.echo(f"Error: Invalid {cpu_id_name()} specification '{cpus}': {e}", err=True)
                sys.exit(2)

        # Parse memory specification
        try:
            memory_bytes = parse_memory_spec(memory)
        except ValueError as e:
            click.echo(f"Error: Invalid memory specification '{memory}': {e}", err=True)
            sys.exit(2)

        # Parse device list
        device_list = parse_device_list(devices)
        virtio_kinds = [v.strip() for v in virtio.split(",") if v.strip()] if virtio else []
        try:
            virtio_nodes(virtio_kinds)
        except ValueError as e:
            raise click.BadParameter(str(e), param_hint="--virtio")

        # Validate instance ID if specified
        if instance_id is not None:
            if instance_id < 1 or instance_id > 511:
                click.echo(
                    f"Error: Instance ID must be in range 1-511, got {instance_id}", err=True
                )
                sys.exit(2)

        debug = ctx.obj.get("debug", False) if ctx and ctx.obj else False

        # Initialize manager
        manager = DeviceTreeManager()

        warnings: List[str] = []
        chosen = {}

        # Define operation to create instance
        def create_instance_operation(current):
            """Operation function to create instance in device tree."""
            warnings.clear()
            if manager.has_instance(name):
                raise ResourceError(f"Instance '{name}' already exists")
            if name in current.instances:
                pass

            # Create modified state
            modified = copy.deepcopy(current)

            # Check if instance ID is already in use (if specified)
            if instance_id is not None:
                existing_ids = {
                    inst.id for inst in modified.instances.values() if inst.id is not None
                }
                if instance_id in existing_ids:
                    # Find which instance uses this ID
                    for inst_name, inst in modified.instances.items():
                        if inst.id == instance_id:
                            raise ResourceError(
                                f"Instance ID {instance_id} is already in use "
                                f"by instance '{inst_name}'"
                            )
                final_instance_id = instance_id
            else:
                final_instance_id = None

            cpu_list, home = place_cpus(modified, cpu_ranges, cores, node, memory_bytes, warnings)

            # Validate CPU allocation (against baseline and existing instances)
            validate_cpu_allocation(modified, cpu_list)

            device_nodes = []
            for ref in device_list:
                device_node = modified.hardware.find_device(ref)
                if device_node is None:
                    raise ResourceError(f"Device '{ref}' is not in the pool")
                device_nodes.append(device_node)

            resources = InstanceResources(
                cpus=cpu_list,
                memory_base=0,
                memory_bytes=memory_bytes,
                devices=device_nodes,
                virtio=virtio_kinds,
                numa_node=home,
            )

            # Create instance
            instance = Instance(
                name=name,
                id=final_instance_id,
                resources=resources,
                message_ring=not static,
            )

            # Add to modified state
            modified.instances[name] = instance
            chosen["resources"] = resources

            return modified

        # Validate only (dry-run)
        if dry_run:
            try:
                current = manager.read_baseline()
                modified = create_instance_operation(current)

                # Get instance details from modified tree
                instance = modified.instances[name]

                _warn(warnings)
                click.echo(f"✓ Validation passed for instance '{name}'")
                _echo_placement(instance.resources)
                click.echo(f"  Memory: {memory}")
                if instance.resources.devices:
                    click.echo(f"  Devices: {', '.join(instance.resources.devices)}")
                click.echo(f"  Instance ID: {instance.id}")

                if debug:
                    dump_overlay_for_debug(manager, current, modified, name, suffix="_dryrun")
                    click.echo()  # Add blank line after debug output

                click.echo("\n✓ Instance would be created (dry-run mode)")
                click.echo("  Remove --dry-run to apply overlay to kernel")
            except (ResourceError, ValidationError) as e:
                click.echo(f"Error: {e}", err=True)
                sys.exit(1)
            except (KernelInterfaceError, ParseError) as e:
                click.echo(f"Error: {e}", err=True)
                sys.exit(1)
            return

        try:
            if debug:
                current = manager.read_baseline()
                modified = create_instance_operation(current)
                dump_overlay_for_debug(manager, current, modified, name)

            tx_id = manager.apply_operation(create_instance_operation)

            _warn(warnings)
            click.echo(f"✓ Created instance '{name}' (transaction {tx_id})")
            _echo_placement(chosen["resources"])
            for index, address in virtio_addresses(virtio_kinds).items():
                _route(name, index, address)
            if verbose:
                instance = manager.read_instance(name)
                click.echo(f"  Instance ID: {instance.id}")
                click.echo(f"  CPUs: {', '.join(map(format_cpu_id, instance.resources.cpus))}")
                click.echo(f"  Memory: {memory}")
                if instance.resources.devices:
                    click.echo(f"  Devices: {', '.join(instance.resources.devices)}")
        except ResourceError as e:
            click.echo(f"Error: Resource allocation failed: {e}", err=True)
            if verbose:
                traceback.print_exc()
            sys.exit(1)
        except ValidationError as e:
            click.echo(f"Error: Validation failed: {e}", err=True)
            if verbose:
                traceback.print_exc()
            sys.exit(1)
        except KernelInterfaceError as e:
            click.echo(f"Error: Kernel interface error: {e}", err=True)
            if verbose:
                traceback.print_exc()
            sys.exit(1)

    except KeyboardInterrupt:
        click.echo("\nOperation cancelled", err=True)
        sys.exit(130)
    except (RuntimeError, OSError) as e:
        click.echo(f"Unexpected error: {e}", err=True)
        if verbose:
            traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    create()  # pylint: disable=no-value-for-parameter

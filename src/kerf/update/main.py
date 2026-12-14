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
Update kernel instance resources.

This command updates hardware resources of an existing kernel instance.
The underlying DTS overlay processes operations in a specific order to ensure
clean resource migration:
  1. memory-remove - Remove memory from instance first
  2. memory-add    - Then add memory to instance
  3. cpu-remove    - Remove CPU from instance first
  4. cpu-add       - Then add CPU to instance
"""

import sys
import copy
from typing import Optional, List, Set, Tuple
import click

from ..create.main import expand_cpu_ranges, parse_cpu_ranges, parse_memory_spec
from ..dtc.parser import DeviceTreeParser
from ..exceptions import KernelInterfaceError, ParseError, ResourceError, ValidationError
from ..init.main import spec_is_empty
from ..models import HardwareInventory
from ..placement import (
    SMT_UNKNOWN,
    cpu_list_warnings,
    cpu_owners,
    grow_cores,
    node_of_cpus,
    partial_cores,
    shrink_cores,
)
from ..resources import (
    find_free_range_from_iomem,
    get_available_cpus,
    get_memory_granule,
    get_instance_regions_from_iomem,
    home_node,
    known_cpu_ids,
    validate_cpu_allocation,
)
from ..runtime import DeviceTreeManager, instance_cpus
from ..topology import format_cpu_id, format_cpu_ids, read_topology
from ..utils import get_instance_id_from_name


def instance_memory_regions(name: str) -> List[Tuple[int, int]]:
    """The instance's memory regions, oldest first, as the kernel lists them."""
    instance_id = get_instance_id_from_name(name)
    if instance_id is None:
        return []
    return get_instance_regions_from_iomem(instance_id, name)


def parse_device_request(spec: str) -> List[str]:
    """
    The devices an instance should hold, where "none" asks for none.

    A device is named by its name ("enp9s0"), PCI address ("0000:09:00.0")
    or pool node name ("pci_0000_09_00_0"), comma-separated.
    """
    if spec_is_empty(spec, "--devices"):
        return []
    return [d.strip() for d in spec.split(',') if d.strip()]


def home_chunks(name: str, tree) -> Tuple[Optional[int], Optional[Set[int]]]:
    """The node an instance lives on and the bases of the pool chunks there, or None for both."""
    node = home_node(instance_memory_regions(name), tree.hardware.memory.regions)
    if node is None:
        return None, None
    return node, {chunk.base for chunk in tree.hardware.memory.regions if chunk.node == node}


def memory_add_base(name: str, old_instance, new_instance, tree) -> Optional[int]:
    """Where the memory growing an instance adds goes, or None when it does not grow."""
    grow_bytes = new_instance.resources.memory_bytes - old_instance.resources.memory_bytes
    if grow_bytes <= 0:
        return None
    granule = get_memory_granule()
    if grow_bytes % granule:
        raise ResourceError(
            f"Cannot grow instance '{name}' by {grow_bytes / (1 << 20):g} MB: "
            f"memory is added in multiples of {granule / (1 << 20):g} MB"
        )
    node, chunk_bases = home_chunks(name, tree)
    base = find_free_range_from_iomem(grow_bytes, granule, chunk_bases=chunk_bases)
    if base is None:
        where = f"on node {node}" if node is not None else ""
        raise ResourceError(
            f"Cannot grow instance '{name}' by {grow_bytes >> 20} MB: "
            f"no pool chunk {where + ' ' if where else ''}has a free range that large"
        )
    return base


def resize_cores(name: str, tree, held: List[int], cores: int, warnings: List[str]) -> List[int]:
    """
    An instance's CPUs once it holds this many whole cores on its node.

    Raises:
        ResourceError: If it holds part of a core, or its node lacks free cores
    """
    topo = read_topology()
    if not topo.smt_known:
        warnings.append(SMT_UNKNOWN)
    universe = known_cpu_ids(tree)
    partial = partial_cores(topo, universe, held)
    if partial:
        raise ResourceError(
            f"Instance '{name}' holds part of cores "
            f"{', '.join(format_cpu_ids(members) for members in partial)}; use --cpus"
        )
    have = len(topo.cores(held))
    if cores < have:
        return shrink_cores(topo, held, cores)
    if cores > have:
        node, _ = home_chunks(name, tree)
        if node is None:
            node = node_of_cpus(topo, held)
        return grow_cores(topo, universe, get_available_cpus(tree), tree.hardware.cpus.kinds,
                          held, cores, node)
    return list(held)


def placement_warnings(name: str, tree, instance_node_name: str, cpu_list: List[int]) -> List[str]:
    """What a hand-picked CPU list for an instance leaves off its node or splits."""
    topo = read_topology()
    node, _ = home_chunks(name, tree)
    owners = {cpu: who for cpu, who in cpu_owners(tree, instance_cpus()).items()
              if who != instance_node_name and cpu not in cpu_list}
    return cpu_list_warnings(topo, known_cpu_ids(tree), cpu_list, owners, node)


def _warn(warnings: List[str]) -> None:
    for warning in warnings:
        click.echo(f"Warning: {warning}", err=True)


def dump_overlay_for_debug(
    manager: DeviceTreeManager,
    instance_name: str,
    old_instance,
    new_instance,
    suffix: str = "",
    pci_ids=None,
) -> None:
    """Dump overlay DTS source to stdout for debugging when --debug is enabled."""
    dtbo_data = manager.overlay_gen.generate_update_overlay(
        instance_name, old_instance, new_instance, pci_ids, instance_memory_regions(instance_name),
        memory_add_base(instance_name, old_instance, new_instance, manager.read_baseline()))

    try:
        import libfdt

        fdt = libfdt.Fdt(dtbo_data)
        parser = DeviceTreeParser()
        parser.fdt = fdt
        dts_lines = parser._fdt_to_dts_recursive(0, 0)  # pylint: disable=protected-access
        dts_content = '\n'.join(dts_lines)

        click.echo(f"Debug: Overlay DTS source for '{instance_name}'{suffix}:")
        click.echo("─" * 70)
        click.echo(dts_content)
        click.echo("─" * 70)
    except Exception as e:
        click.echo(f"Debug: Failed to convert overlay to DTS: {e}", err=True)


@click.command(name='update')
@click.argument('name', required=True)
@click.option('--cpus', '-c',
              help='Update CPU allocation: CPU IDs (e.g., "4-7" for range, "4,5,6,7" for list)')
@click.option('--cores', type=int,
              help='Grow or shrink the instance to this many whole cores on its NUMA node. '
                   'Mutually exclusive with --cpus')
@click.option('--memory', '-m',
              help='Update memory allocation (e.g., "2GB", "2048MB")')
@click.option('--devices', '-d',
              help='The devices the instance should hold, by name, PCI address or node name '
                   '(comma-separated, e.g. "enp9s0,0000:0a:00.0"), or "none" for no devices')
@click.option('--dry-run', is_flag=True, help='Validate without applying to kernel')
@click.option('--verbose', '-v', is_flag=True, help='Verbose output')
@click.pass_context
def update(
    ctx: click.Context,
    name: str,
    cpus: Optional[str],
    cores: Optional[int],
    memory: Optional[str],
    devices: Optional[str],
    dry_run: bool,
    verbose: bool
):
    """
    Update resources of an existing kernel instance.

    This command updates CPU, memory, and/or device resources for an instance.
    Operations are processed in order: memory-remove, memory-add, cpu-remove, cpu-add,
    device-remove, device-add.

    At least one of --cpus, --cores, --memory, or --devices must be specified.

    Memory and cores are added on the NUMA node the instance's memory is
    on, and nowhere else.

    Examples:

        \b
        # Update CPUs only
        kerf update web-server --cpus=8-15

        \b
        # Grow or shrink to three whole cores on the instance's node
        kerf update web-server --cores=3

        \b
        # Update memory only
        kerf update web-server --memory=4GB

        \b
        # Update devices
        kerf update web-server --devices=0000:09:00.0,0000:0a:00.0

        \b
        # Update CPUs, memory, and devices
        kerf update web-server --cpus=8-15 --memory=4GB --devices=0000:09:00.0

        \b
        # Validate without applying
        kerf update web-server --cpus=8-15 --memory=4GB --dry-run
    """
    try:
        if not cpus and cores is None and not memory and devices is None:
            click.echo("Error: At least one of --cpus, --cores, --memory, or --devices must be specified",
                       err=True)
            sys.exit(2)

        if cpus and cores is not None:
            click.echo("Error: --cpus and --cores are mutually exclusive", err=True)
            sys.exit(2)

        if cores is not None and cores <= 0:
            click.echo(f"Error: --cores must be positive, got {cores}", err=True)
            sys.exit(2)

        debug = ctx.obj.get('debug', False) if ctx and ctx.obj else False

        manager = DeviceTreeManager()

        if not manager.has_instance(name):
            click.echo(f"Error: Instance '{name}' does not exist", err=True)
            sys.exit(1)

        cpu_ranges = None
        if cpus:
            try:
                cpu_ranges = parse_cpu_ranges(cpus)
            except ValueError as e:
                click.echo(f"Error: Invalid CPU specification '{cpus}': {e}", err=True)
                sys.exit(2)

        memory_bytes = None
        if memory:
            try:
                memory_bytes = parse_memory_spec(memory)
            except ValueError as e:
                click.echo(f"Error: Invalid memory specification '{memory}': {e}", err=True)
                sys.exit(2)

        device_list = None
        if devices is not None:
            try:
                device_list = parse_device_request(devices)
            except ValueError as e:
                click.echo(f"Error: Invalid device specification '{devices}': {e}", err=True)
                sys.exit(2)

        pci_ids = {}
        warnings: List[str] = []

        def update_instance_operation(current):
            """Operation function to update instance resources. Returns (old_instance, new_instance)."""
            warnings.clear()
            parser = DeviceTreeParser()
            try:
                dtb = manager.read_instance_dtb(name)
                existing_instance = parser.parse_instance_dtb_from_bytes(dtb)
                held = parser.parse_instance_devices_from_bytes(dtb)
            except ParseError as e:
                raise ResourceError(f"Failed to parse instance '{name}' device_tree: {e}") from e
            instance_node_name = existing_instance.name

            # A device is named against the pool and what the instance holds;
            # the instances record node names, the kernel wants addresses.
            known = {**current.hardware.devices, **held}
            pci_ids.update({k: d.pci_id for k, d in known.items() if d.pci_id})
            device_nodes = None
            if device_list is not None:
                device_nodes = []
                for ref in device_list:
                    node = HardwareInventory(cpus=None, memory=None, devices=known).find_device(ref)
                    if node is None:
                        raise ResourceError(f"Device '{ref}' is neither in the pool nor held by '{name}'")
                    device_nodes.append(node)

            modified = copy.deepcopy(current)
            modified.instances[instance_node_name] = copy.deepcopy(existing_instance)

            cpu_list = None
            if cores is not None:
                cpu_list = resize_cores(name, modified, existing_instance.resources.cpus, cores, warnings)
            elif cpu_ranges is not None:
                cpu_list = expand_cpu_ranges(cpu_ranges, known_cpu_ids(modified))
                warnings.extend(placement_warnings(name, modified, instance_node_name, cpu_list))
                current_cpus = set(existing_instance.resources.cpus)
                requested_cpus = set(cpu_list)
                new_cpus = requested_cpus - current_cpus

                if new_cpus:
                    validate_cpu_allocation(modified, sorted(new_cpus), exclude_instance=instance_node_name)

            updated_instance = copy.deepcopy(existing_instance)
            if cpu_list is not None:
                updated_instance.resources.cpus = cpu_list
            if memory_bytes is not None:
                updated_instance.resources.memory_bytes = memory_bytes
            if device_nodes is not None:
                updated_instance.resources.devices = device_nodes

            memory_add_base(name, existing_instance, updated_instance, current)
            return (existing_instance, updated_instance)

        if dry_run:
            try:
                current = manager.read_baseline()
                old_instance, new_instance = update_instance_operation(current)

                _warn(warnings)
                click.echo(f"✓ Validation passed for updating instance '{name}'")
                if cpu_ranges is not None or cores is not None:
                    click.echo(f"  CPUs: {', '.join(map(format_cpu_id, new_instance.resources.cpus))}")
                if memory_bytes is not None:
                    click.echo(f"  Memory: {memory}")

                if debug:
                    dump_overlay_for_debug(manager, name, old_instance, new_instance, suffix="_dryrun",
                                           pci_ids=pci_ids)
                    click.echo()

                click.echo("\n✓ Instance would be updated (dry-run mode)")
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
                old_instance, new_instance = update_instance_operation(current)
                click.echo(f"\nDebug: Old instance: CPUs={format_cpu_ids(old_instance.resources.cpus)}, Devices={old_instance.resources.devices}")
                click.echo(f"Debug: New instance: CPUs={format_cpu_ids(new_instance.resources.cpus)}, Devices={new_instance.resources.devices}")
                dump_overlay_for_debug(manager, name, old_instance, new_instance, pci_ids=pci_ids)

            def apply_update_operation(current):
                old_instance, new_instance = update_instance_operation(current)
                dtbo_data = manager.overlay_gen.generate_update_overlay(
                    name, old_instance, new_instance, pci_ids, instance_memory_regions(name),
                    memory_add_base(name, old_instance, new_instance, current))
                return dtbo_data

            with manager.lock():
                current = manager.read_baseline()
                dtbo_data = apply_update_operation(current)

                tx_id = manager.apply_dtbo(dtbo_data)

            _warn(warnings)
            click.echo(f"✓ Updated instance '{name}' (transaction {tx_id})")
            if verbose:
                current = manager.read_baseline()
                _, new_instance = update_instance_operation(current)
                click.echo(f"  Instance ID: {new_instance.id}")
                click.echo(f"  CPUs: {', '.join(map(format_cpu_id, new_instance.resources.cpus))}")
                click.echo(f"  Memory: {new_instance.resources.memory_bytes} bytes")
        except ResourceError as e:
            click.echo(f"Error: Resource allocation failed: {e}", err=True)
            if verbose:
                import traceback
                traceback.print_exc()
            sys.exit(1)
        except ValidationError as e:
            click.echo(f"Error: Validation failed: {e}", err=True)
            if verbose:
                import traceback
                traceback.print_exc()
            sys.exit(1)
        except KernelInterfaceError as e:
            click.echo(f"Error: Kernel interface error: {e}", err=True)
            if verbose:
                import traceback
                traceback.print_exc()
            sys.exit(1)

    except KeyboardInterrupt:
        click.echo("\nOperation cancelled", err=True)
        sys.exit(130)
    except Exception as e:
        click.echo(f"Unexpected error: {e}", err=True)
        if verbose:
            import traceback
            traceback.print_exc()
        sys.exit(1)


if __name__ == '__main__':
    update()

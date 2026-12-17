# Copyright 2025 Multikernel Technologies, Inc.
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

"""
Show kernel instance information and baseline hardware resources.

This command displays baseline hardware resources from /sys/fs/multikernel/device_tree,
instance information from /sys/fs/multikernel/instances/*, and what the kernel says
about each loaded image in an organized format.
"""

import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import click
import libfdt

from .. import instance
from ..baseline import BaselineManager
from ..dtc.parser import DeviceTreeParser
from ..exceptions import KernelInterfaceError, ParseError
from ..metadata import load_instance_metadata
from ..models import DeviceInfo, GlobalDeviceTree, PoolMemoryRegion
from ..pool_diff import ANY_NODE
from ..resources import get_instance_regions_from_iomem, get_pool_allocated_bytes, home_node
from ..runtime import DeviceTreeManager
from ..topology import format_cpu_ids, format_cpu_ranges, read_topology
from ..utils import get_instance_id_from_name, get_instance_status, resolve_instance


def get_all_instance_names() -> List[str]:
    """
    Get list of all instance names from /sys/fs/multikernel/instances/.

    Returns:
        List of instance names (directory names)
    """
    instances_dir = Path("/sys/fs/multikernel/instances")

    if not instances_dir.exists():
        return []

    instance_names = []
    try:
        for inst_dir in instances_dir.iterdir():
            if inst_dir.is_dir() and not inst_dir.name.startswith("."):
                instance_names.append(inst_dir.name)
    except (OSError, IOError):
        pass

    return sorted(instance_names)


def read_instance_info(name: str) -> Dict[str, Any]:
    """
    Read instance information from /sys/fs/multikernel/instances/{name}/.

    Args:
        name: Instance name

    Returns:
        Dictionary with instance information (id, status, etc.)
    """
    info = {
        "name": name,
        "id": None,
        "status": None,
    }

    instance_dir = Path(f"/sys/fs/multikernel/instances/{name}")

    if not instance_dir.exists():
        return info

    instance_id = get_instance_id_from_name(name)
    if instance_id is not None:
        info["id"] = str(instance_id)

    status = get_instance_status(name)
    if status is not None:
        info["status"] = status

    # Try to read any other files in the instance directory
    try:
        for file_path in instance_dir.iterdir():
            if file_path.is_file() and file_path.name not in ["id", "status"]:
                try:
                    if file_path.name == "device_tree":
                        try:
                            with open(file_path, "rb") as f:
                                file_data = f.read()

                            if file_data and len(file_data) > 0:
                                try:
                                    parser = DeviceTreeParser()
                                    fdt = libfdt.Fdt(file_data)
                                    parser.fdt = fdt

                                    dts_lines = parser._fdt_to_dts_recursive(0, 0)  # pylint: disable=protected-access
                                    dts_content = "\n".join(dts_lines)

                                    if not dts_content.startswith("/dts-v1/"):
                                        dts_content = "/dts-v1/;\n\n" + dts_content
                                    info["device_tree_source"] = dts_content
                                    info["devices"] = \
                                        parser.parse_instance_devices_from_bytes(file_data)
                                except Exception:
                                    pass
                        except (OSError, IOError):
                            pass
                except (OSError, IOError):
                    pass
    except (OSError, IOError):
        pass

    return info


def read_loaded_image(instance_id: int) -> Optional[Dict[str, str]]:
    """
    Ask the kernel about the image loaded for an instance.

    Returns:
        What it says about the image, or None if the instance has none or
        cannot be asked
    """
    try:
        fd = instance.open_instance(instance_id)
    except OSError:
        return None
    try:
        return {"cmdline": instance.loaded_cmdline(fd)}
    except OSError:
        return None
    finally:
        os.close(fd)


def display_baseline_info(tree: GlobalDeviceTree):
    """
    Display formatted baseline hardware information.

    Args:
        tree: GlobalDeviceTree containing hardware resources
    """
    click.echo(f"\n{'=' * 80}")
    click.echo("Baseline Hardware Resources")
    click.echo(f"{'=' * 80}")

    hardware = tree.hardware

    # CPU Information
    click.echo("\n  CPUs:")
    click.echo(f"    Total:           {hardware.cpus.total}")
    # A tree read back from the kernel describes the pool, not the host, so
    # it carries no host-reserved list worth a line.
    if hardware.cpus.host_reserved:
        click.echo(
            f"    Host Reserved:   {len(hardware.cpus.host_reserved)} cpus: {format_cpu_ids(hardware.cpus.host_reserved)}"
        )
    if hardware.cpus.available_free is not None:
        click.echo(
            f"    Pool CPUs:       {len(hardware.cpus.available)} cpus: {format_cpu_ids(hardware.cpus.available)}"
        )
        click.echo(
            f"    Available CPUs:  {len(hardware.cpus.available_free)} cpus: {format_cpu_ids(hardware.cpus.available_free)}"
        )
    else:
        click.echo(
            f"    Available:       {len(hardware.cpus.available)} cpus: {format_cpu_ids(hardware.cpus.available)}"
        )
    if hardware.cpus.unclaimed:
        click.echo(
            f"    Unclaimed CPUs:  {len(hardware.cpus.unclaimed)} cpus: {format_cpu_ids(hardware.cpus.unclaimed)}"
            " (never booted by the host, always in the pool)"
        )
    for kind in sorted(set(hardware.cpus.kinds.values())):
        of_kind = sorted(cpu for cpu, k in hardware.cpus.kinds.items() if k == kind)
        click.echo(f"    Kind {kind}:          {len(of_kind)} cpus: {format_cpu_ids(of_kind)}"
                   + (" (the host's)" if kind == 0 else ""))

    # Memory Information
    click.echo("\n  Memory:")
    # total_bytes/host_reserved_bytes are 0 when the tree only carries pool
    # sizes read back from the kernel, not a system-wide total.
    if hardware.memory.total_bytes:
        total_gb = hardware.memory.total_bytes / (1024**3)
        click.echo(f"    Total:           {total_gb:.2f} GB ({hardware.memory.total_bytes} bytes)")
    if hardware.memory.host_reserved_bytes:
        reserved_gb = hardware.memory.host_reserved_bytes / (1024**3)
        click.echo(
            f"    Host Reserved:   {reserved_gb:.2f} GB ({hardware.memory.host_reserved_bytes} bytes)"
        )

    # /proc/iomem is the source of truth for the pool chunks and the
    # instance allocations carved out of them; the baseline tree only
    # snapshots the pool as of the last transaction.
    click.echo("\n  Memory Pool:")
    if not hardware.memory.regions:
        click.echo("    No memory pool configured")
    else:
        for region in hardware.memory.regions:
            node = "" if region.node == ANY_NODE else f" node {region.node}"
            click.echo(
                f"    Chunk:           {hex(region.base)}  "
                f"{region.size / (1024**3):.2f} GB{node}"
            )

        usage = get_pool_allocated_bytes()
        if usage is not None:
            _, pool_bytes, allocated_bytes = usage
            available_bytes = pool_bytes - allocated_bytes
            allocated_gb = allocated_bytes / (1024**3)
            available_gb = available_bytes / (1024**3)
            click.echo(f"    Pool Allocated:  {allocated_gb:.2f} GB ({allocated_bytes} bytes)")
            click.echo(f"    Pool Available:  {available_gb:.2f} GB ({available_bytes} bytes)")
        else:
            click.echo("    Pool Usage:      unknown, /proc/iomem shows addresses only to root")

    _display_devices(hardware.devices)


def _display_devices(devices: Dict[str, DeviceInfo]):
    if not devices:
        return
    click.echo("\n  Devices:")
    for device_name, device_info in sorted(devices.items()):
        click.echo(f"    {device_name}:")
        if device_info.label:
            click.echo(f"      Label:         {device_info.label}")
        if device_info.compatible:
            click.echo(f"      Compatible:    {device_info.compatible}")
        if device_info.device_type:
            click.echo(f"      Type:          {device_info.device_type}")
        if device_info.pci_id:
            click.echo(f"      PCI ID:        {device_info.pci_id}")
        if device_info.iommu_base is not None:
            click.echo(f"      IOMMU Unit:    0x{device_info.iommu_base:x}")
        if device_info.sriov_vfs:
            click.echo(f"      SR-IOV VFs:    {device_info.sriov_vfs} total")
            if device_info.available_vfs:
                click.echo(f"      Available VFs: {device_info.available_vfs}")
        if device_info.namespaces:
            click.echo(f"      Namespaces:    {device_info.namespaces} total")
            if device_info.available_ns:
                click.echo(f"      Available NS:  {device_info.available_ns}")


def _display_kernel_metadata(metadata: Dict, verbose: bool = False):
    """Display the load metadata rows of the Kernel Image section."""
    kernel = metadata.get("kernel") or {}
    if kernel.get("path"):
        click.echo(f"    {'Image':15} {kernel['path']}")
    image_format = kernel.get("format")
    if image_format == "bzImage":
        compression = kernel.get("compression")
        detail = "vmlinux extracted at load"
        if compression:
            detail = f"{compression} compressed, {detail}"
        click.echo(f"    {'Format':15} bzImage ({detail})")
    elif image_format:
        detail = ["ELF"] if image_format == "vmlinux" else []
        if kernel.get("compression"):
            detail.append(f"{kernel['compression']} compressed, unpacked at load")
        suffix = f" ({', '.join(detail)})" if detail else ""
        click.echo(f"    {'Format':15} {image_format}{suffix}")
    if kernel.get("version"):
        click.echo(f"    {'Version':15} {kernel['version']}")
    initrd = metadata.get("initrd")
    if initrd:
        initrd_line = initrd.get("path", "")
        if initrd.get("compression") == "cpio":
            initrd_line += " (uncompressed cpio)"
        elif initrd.get("compression"):
            initrd_line += f" ({initrd['compression']} compressed)"
        click.echo(f"    {'Initrd':15} {initrd_line}")
    # Of the last start, since each run picks its own
    lockdown = (metadata.get("last_run") or {}).get("lockdown")
    if lockdown:
        lockdown_line = lockdown["level"]
        if lockdown.get("deny"):
            lockdown_line += f", deny {','.join(lockdown['deny'])}"
            if lockdown.get("pinned"):
                lockdown_line += " (pinned, spawn root can lift it)"
        click.echo(f"    {'Lockdown':15} {lockdown_line}")
    if metadata.get("loaded_at"):
        click.echo(f"    {'Loaded At':15} {metadata['loaded_at']}")
    if verbose:
        if kernel.get("sha256"):
            click.echo(f"    {'Sha256':15} {kernel['sha256']}")
        if initrd and initrd.get("sha256"):
            click.echo(f"    {'Initrd Sha256':15} {initrd['sha256']}")


def _display_rootfs_metadata(rootfs: Dict, verbose: bool = False):
    """Display the Rootfs section recorded for --image / --rootfs-dir loads."""
    click.echo("\n  Rootfs:")
    if rootfs.get("source") == "docker":
        if rootfs.get("image"):
            click.echo(f"    {'Image':15} {rootfs['image']}")
        if verbose and rootfs.get("image_id"):
            click.echo(f"    {'Image Id':15} {rootfs['image_id']}")
        if verbose and rootfs.get("path"):
            click.echo(f"    {'Extracted To':15} {rootfs['path']}")
    elif rootfs.get("source") == "qcow2" and rootfs.get("path"):
        click.echo(f"    {'Source':15} {rootfs['path']} (qcow2)")
    elif rootfs.get("path"):
        click.echo(f"    {'Source':15} {rootfs['path']} (directory)")
    if rootfs.get("entrypoint"):
        click.echo(f"    {'Entrypoint':15} {rootfs['entrypoint']}")
    daxfs = rootfs.get("daxfs") or {}
    if daxfs.get("phys_addr") is not None:
        click.echo(
            f"    {'Daxfs':15} phys=0x{daxfs['phys_addr']:x}, size={daxfs.get('size')}"
        )


def describe_placement(cpus: List[int], regions: List[Tuple[int, int]],
                       chunks: List[PoolMemoryRegion], topo) -> Dict[str, Any]:
    """
    Where an instance sits: its node, its CPUs and cores, and the CPUs off that node.

    Args:
        cpus: The instance's CPUs
        regions: The instance's (base, size) memory regions
        chunks: The pool chunks, with their nodes
        topo: Topology of the host
    """
    node = home_node(regions, chunks)
    off: Dict[int, List[int]] = {}
    for cpu in cpus:
        cpu_node = topo.node(cpu)
        if node is not None and cpu_node is not None and cpu_node != node:
            off.setdefault(cpu_node, []).append(cpu)
    return {
        "node": node,
        "cpus": sorted(cpus),
        "cores": len(topo.cores(cpus)) if topo.smt_known else None,
        "off_node": off,
        "memory_bytes": sum(size for _, size in regions),
    }


def instance_placement(name: str, instance_id: Optional[int],
                       tree: Optional[GlobalDeviceTree]) -> Optional[Dict[str, Any]]:
    """describe_placement() for a live instance, or None if the kernel does not say."""
    try:
        cpus = DeviceTreeManager().read_instance(name).resources.cpus
    except (KernelInterfaceError, ParseError):
        return None
    regions = get_instance_regions_from_iomem(instance_id, name) if instance_id else []
    chunks = tree.hardware.memory.regions if tree else []
    return describe_placement(cpus, regions, chunks, read_topology())


def _display_placement(placement: Dict[str, Any]):
    if placement["node"] is not None:
        click.echo(f"  Node:            {placement['node']}")
    cpus = placement["cpus"]
    detail = f"{len(cpus)} CPUs"
    if placement["cores"] is not None:
        detail += f", {placement['cores']} core{'' if placement['cores'] == 1 else 's'}"
    for node, ids in sorted(placement["off_node"].items()):
        detail += f"; {format_cpu_ranges(ids)} on node {node}"
    click.echo(f"  CPUs:            {format_cpu_ranges(cpus)} ({detail})")
    if placement["memory_bytes"]:
        click.echo(f"  Memory:          {placement['memory_bytes'] / (1024**3):.2f} GB")


def display_instance_info(
    instance_info: Dict[str, Any],
    image: Optional[Dict[str, str]] = None,
    verbose: bool = False,
    metadata: Optional[Dict] = None,
    placement: Optional[Dict[str, Any]] = None,
):
    """
    Display formatted instance information.

    Args:
        instance_info: Instance information dictionary
        image: What the kernel says about the loaded image, if there is one
        verbose: Whether to show verbose information
        metadata: Optional load metadata recorded by kerf load
        placement: Where the instance sits, from describe_placement()
    """
    if not image:
        # A record without a loaded image is left over from an earlier load
        metadata = None

    name = instance_info.get("name", "unknown")
    instance_id = instance_info.get("id")
    status = instance_info.get("status")

    # Header
    click.echo(f"\n{'=' * 80}")
    click.echo(f"Instance: {name}")
    click.echo(f"{'=' * 80}")

    # Basic info
    if instance_id:
        click.echo(f"  ID:              {instance_id}")
    if status:
        click.echo(f"  Status:          {status}")
    if placement:
        _display_placement(placement)

    # Kernel image information from the kernel plus load metadata
    if image:
        click.echo("\n  Kernel Image:")
        for key, value in image.items():
            key_display = key.replace("_", " ").title()
            click.echo(f"    {key_display:15} {value}")
        if metadata:
            _display_kernel_metadata(metadata, verbose)
    elif instance_id and verbose:
        click.echo("\n  Kernel Image:     (not loaded)")

    if metadata and metadata.get("rootfs"):
        _display_rootfs_metadata(metadata["rootfs"], verbose)

    _display_devices(instance_info.get("devices"))

    # Device tree source
    if "device_tree_source" in instance_info and instance_info["device_tree_source"]:
        dts = instance_info["device_tree_source"]
        try:
            if isinstance(dts, bytes):
                dts = dts.decode("utf-8", errors="replace")
            elif not isinstance(dts, str):
                dts = str(dts)

            if dts.strip().startswith("/dts-v1/") or dts.strip().startswith("/"):
                click.echo("\n  Device Tree:")
                dts_lines = dts.split("\n")
                for line in dts_lines:
                    if line.strip():
                        click.echo(f"    {line}")
            else:
                pass
        except (UnicodeDecodeError, AttributeError):
            pass

    other_fields = {
        k: v
        for k, v in instance_info.items()
        if k not in ["name", "id", "status", "device_tree_source"]
        and v
        and isinstance(v, str)
        and len(v) < 1000  # Skip very long or binary data
        and not any(ord(c) < 32 and c not in "\t\n\r" for c in v[:100])
    }  # Skip binary
    if other_fields:
        click.echo("\n  Additional Info:")
        for key, value in other_fields.items():
            key_display = key.replace("_", " ").title()
            # Truncate long values
            if len(str(value)) > 60:
                value_str = str(value)[:57] + "..."
            else:
                value_str = str(value)
            click.echo(f"    {key_display:15} {value_str}")


@click.command(name="show")
@click.argument("name", required=False)
@click.option("--verbose", "-v", is_flag=True, help="Verbose output")
def show(name: Optional[str], verbose: bool):
    """
    Show kernel instance information and baseline hardware resources.

    This command combines what the kernel says about each loaded image with instance
    information from /sys/fs/multikernel/instances/* and baseline hardware resources from
    /sys/fs/multikernel/device_tree in an organized format.

    Without an instance name, it shows baseline and all instances.
    With a specific instance name, it shows only that instance (no baseline).

    Examples:

        \b
        kerf show
        kerf show web-server
        kerf show --verbose
    """
    try:
        if name:
            # Show specific instance
            _, instance_id = resolve_instance(name, None)

            # Get instance information
            instance_info = read_instance_info(name)

            image = read_loaded_image(instance_id)

            try:
                tree = BaselineManager().read_baseline()
            except (ParseError, KernelInterfaceError):
                tree = None

            # Display information
            display_instance_info(
                instance_info, image, verbose,
                metadata=load_instance_metadata(instance_id),
                placement=instance_placement(name, instance_id, tree),
            )
        else:
            # Show all instances and baseline
            instance_names = get_all_instance_names()

            # Try to read and display baseline
            baseline_manager = BaselineManager()
            tree = None
            try:
                tree = baseline_manager.read_baseline()
            except ParseError:
                # Once the pool is torn down /resources describes the host and
                # carries no pool branch to parse.
                click.echo("\nNo memory pool configured")
            except KernelInterfaceError as e:
                if verbose:
                    click.echo(f"\nWarning: Could not read baseline: {e}", err=True)
            else:
                display_baseline_info(tree)

            if not instance_names:
                click.echo("\n" + "=" * 80)
                click.echo("No instances found in /sys/fs/multikernel/instances/")
                sys.exit(0)

            # Display summary header
            click.echo(f"\n{'=' * 80}")
            click.echo("Multikernel Instances")
            click.echo("=" * 80)
            click.echo(f"Total instances: {len(instance_names)}")
            click.echo()

            # Display each instance
            for inst_name in instance_names:
                instance_info = read_instance_info(inst_name)
                instance_id_str = instance_info.get("id")

                image = None
                instance_id = None
                if instance_id_str:
                    try:
                        instance_id = int(instance_id_str)
                        image = read_loaded_image(instance_id)
                    except (ValueError, TypeError):
                        pass

                display_instance_info(
                    instance_info, image, verbose,
                    metadata=load_instance_metadata(instance_id) if image else None,
                    placement=instance_placement(inst_name, instance_id, tree),
                )

            click.echo()

    except KeyboardInterrupt:
        click.echo("\nOperation cancelled", err=True)
        sys.exit(130)
    except click.ClickException:
        raise
    except Exception as e:
        click.echo(f"Unexpected error: {e}", err=True)
        if verbose:
            import traceback

            traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    show()

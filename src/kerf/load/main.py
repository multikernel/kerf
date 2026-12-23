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
Kernel loading subcommand implementation using kexec_file_load syscall.
"""

import errno
import os
import platform
import sys
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import click

from ..metadata import (
    inspect_initrd_image,
    inspect_kernel_image,
    save_instance_metadata,
)
from ..initrd import InitrdError, open_initrd_with_kerf_init
from ..instance import KEXEC_FILE_DEBUG, busy_note, load_image
from ..lockdown import image_supports_lockdown
from ..rootfs import release_rootfs
from ..models import InstanceState
from ..utils import get_instance_status, resolve_instance
from ..signature import kexec_signatures_enforced
from ..vmlinuz import (
    BZIMAGE_HEADER_SIZE,
    VmlinuzError,
    is_bzimage,
    is_compressed_image,
    open_kernel_fd,
)


# What a spawn kernel cannot do without, per architecture. On arm64 the host
# can only force a wedged spawn down with a stop interrupt, and that reaches
# a CPU that has interrupts off only when the spawn runs with pseudo-NMIs
# (it must also be built with CONFIG_ARM64_PSEUDO_NMI).
REQUIRED_KERNEL_PARAMS = {
    "aarch64": ("irqchip.gicv3_pseudo_nmi=1",),
    "arm64": ("irqchip.gicv3_pseudo_nmi=1",),
}


def required_kernel_params(cmdline_parts: List[str], arch: Optional[str] = None) -> List[str]:
    """
    The parameters that must still be appended to a spawn's command line.

    The kernel honors the last setting of a parameter, so one that the
    command line sets differently is appended again and wins; one whose
    last setting already is the required one is left alone.

    Args:
        cmdline_parts: The command line so far, as it will be joined
        arch: Architecture to decide for instead of this machine's

    Returns:
        Parameters to append, in order
    """
    arch = (arch or platform.machine()).lower()
    words = " ".join(cmdline_parts).split()
    missing = []
    for param in REQUIRED_KERNEL_PARAMS.get(arch, ()):
        key = param.split("=", 1)[0] + "="
        settings = [word for word in words if word.startswith(key)]
        if not settings or settings[-1] != param:
            missing.append(param)
    return missing


@click.command()
@click.pass_context
@click.argument("name", required=False)
@click.option("--kernel", "-k", help="Path to kernel image file (optional with --qcow2)")
@click.option("--initrd", "-i", help="Path to initrd image file (optional)")
@click.option("--cmdline", "-c", help="Boot command line parameters")
@click.option("--id", type=int, help="Multikernel instance ID (1-511)")
@click.option("--image", help="Docker image to use as rootfs (e.g., nginx:latest)")
@click.option("--entrypoint", help="Override image entrypoint for init")
@click.option("--rootfs-dir", help="Use existing directory as rootfs instead of Docker image")
@click.option(
    "--qcow2",
    help="qcow2 VM image to boot: its root filesystem and, unless --kernel is given, its kernel",
)
@click.option("--verbose", "-v", is_flag=True, help="Verbose output")
def load(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    ctx: click.Context,
    name: Optional[str],
    kernel: Optional[str],
    initrd: Optional[str],
    cmdline: Optional[str],
    id: Optional[int],
    image: Optional[str],
    entrypoint: Optional[str],
    rootfs_dir: Optional[str],
    qcow2: Optional[str],
    verbose: bool,
):
    """
    Load kernel image using kexec_file_load syscall.

    This command loads a kernel image into memory using the kexec_file_load
    syscall. The kernel is loaded in multikernel mode with the specified ID.

    Both an uncompressed ELF vmlinux and a compressed bzImage (vmlinuz) are
    accepted. For a bzImage, the embedded vmlinux is extracted in userspace
    before loading, since the kernel side only accepts ELF images. Note that
    an extracted vmlinux carries no signature, so this will not work on
    hosts enforcing kexec signature verification (Secure Boot lockdown).

    On arm64 and RISC-V the kernel is a flat Image, and one compressed as a
    whole (Image.gz, which is what /boot/vmlinuz is there) is unpacked in
    userspace the same way.

    The command line built here is what kerf start begins with for every
    run; it adds the console and what its own options ask for, such as
    --lockdown.
    kerf-init is added to an --initrd so that kerf start --deny can run it
    first; it does nothing unless a start asks for it.

    When --image, --rootfs-dir or --qcow2 is provided, a daxfs image is created and the
    kernel boots directly into daxfs as root filesystem (no initrd needed if
    daxfs is built into the kernel).

    With --qcow2, the root filesystem of a VM image becomes the daxfs root.
    It boots with "rw fstab=no": systemd ignores the image's /etc/fstab,
    whose block devices do not exist in the spawn, and mounts the root
    read-write. The kernel is taken from the image unless --kernel is given, and
    the entrypoint defaults to /sbin/init and runs as PID 1: kerf-init hands
    over to it (kerf.init=), so it is one path without arguments and kerf exec
    is not available. The initramfs inside the image is not used, and nothing
    is written back to the image.

    If the spawn kernel builds daxfs as a module, pass --initrd with an
    initramfs containing daxfs.ko and an init that loads the module, mounts
    daxfs using the rootflags= parameters from the command line, and
    switch_roots into it (exec'ing init= from the command line).

    Examples:

        \b
        kerf load web-server --kernel=/boot/vmlinuz --initrd=/boot/initrd.img \\
                 --cmdline="root=/dev/sda1"
        kerf load --kernel=/boot/vmlinuz --initrd=/boot/initrd.img \\
                 --cmdline="root=/dev/sda1" --id=1

        \b
        # Load with Docker image as rootfs
        kerf load web-server --kernel=/boot/vmlinuz --image=nginx:latest

        \b
        # Load with custom entrypoint
        kerf load worker --kernel=/boot/vmlinuz --image=python:3.11 \\
                 --entrypoint=/app/worker.py

        \b
        # Load with pre-extracted rootfs directory
        kerf load custom --kernel=/boot/vmlinuz --rootfs-dir=/mnt/rootfs \\
                 --entrypoint=/sbin/init

        \b
        # Boot a VM image, with the kernel it ships
        kerf load vm1 --qcow2=fedora-cloud.qcow2
    """
    undo = ExitStack()
    try:
        if image and rootfs_dir:
            click.echo("Error: --image and --rootfs-dir are mutually exclusive", err=True)
            sys.exit(2)

        if qcow2 and (image or rootfs_dir):
            click.echo("Error: --qcow2 cannot be combined with --image or --rootfs-dir", err=True)
            sys.exit(2)

        if not kernel and not qcow2:
            raise click.UsageError("Missing option '--kernel' (required unless --qcow2 is given)")

        if rootfs_dir and not entrypoint:
            click.echo("Error: --entrypoint is required when using --rootfs-dir", err=True)
            sys.exit(2)

        if entrypoint and not image and not rootfs_dir and not qcow2:
            click.echo("Error: --entrypoint requires --image, --rootfs-dir or --qcow2", err=True)
            sys.exit(2)

        instance_name, instance_id = resolve_instance(name, id)
        if verbose:
            click.echo(f"Instance name: {instance_name} (ID: {instance_id})")

        # Building a rootfs replaces the one a loaded kernel boots or runs from
        status = (get_instance_status(instance_name) or "").lower()
        if status == InstanceState.ACTIVE.value:
            click.echo(f"Error: Instance '{instance_name}' is running.", err=True)
            click.echo(
                f"Note: Stop it and unload it first: kerf kill {instance_name}; "
                f"kerf unload {instance_name}", err=True
            )
            sys.exit(1)
        if status == InstanceState.LOADED.value:
            click.echo(f"Error: Instance '{instance_name}' already has a kernel loaded.", err=True)
            click.echo(f"Note: Unload it first: kerf unload {instance_name}", err=True)
            sys.exit(1)

        # Validate kernel file. With --qcow2 it is optional: without it the
        # kernel of the image is used.
        kernel_path = None
        if kernel:
            kernel_path = Path(kernel)
            if not kernel_path.exists():
                click.echo(f"Error: Kernel image '{kernel}' does not exist", err=True)
                sys.exit(3)  # File I/O error

            if not kernel_path.is_file():
                click.echo(f"Error: '{kernel}' is not a regular file", err=True)
                sys.exit(3)

            if verbose:
                click.echo(f"Kernel image: {kernel_path}")

        qcow2_path = None
        if qcow2:
            qcow2_path = Path(os.path.abspath(qcow2))
            if not qcow2_path.is_file():
                click.echo(f"Error: qcow2 image '{qcow2}' does not exist", err=True)
                sys.exit(3)

            if verbose:
                click.echo(f"qcow2 image: {qcow2_path}")

        # Validate initrd file if provided
        initrd_path = None
        if initrd:
            initrd_path = Path(initrd)
            if not initrd_path.exists():
                click.echo(f"Error: Initrd image '{initrd}' does not exist", err=True)
                sys.exit(3)

            if not initrd_path.is_file():
                click.echo(f"Error: '{initrd}' is not a regular file", err=True)
                sys.exit(3)

            if verbose:
                click.echo(f"Initrd image: {initrd_path}")

        # Handle Docker image, rootfs directory or qcow2 image
        daxfs_image = None
        init_path = None
        image_id = None
        kernel_fd = -1  # already open when the kernel comes from a qcow2 image
        image_kernel_name = ""

        if image or rootfs_dir or qcow2:
            undo.callback(release_rootfs, instance_name)

        if image:
            from ..docker.image import extract_image, DockerError
            from ..daxfs import create_daxfs_image, DaxfsError

            try:
                if verbose:
                    click.echo(f"Extracting Docker image: {image}")

                rootfs_path, default_cmd, image_id = extract_image(image, instance_name)

                if verbose:
                    click.echo(f"Rootfs extracted to: {rootfs_path}")
                    click.echo(f"Image command: {default_cmd}")

                if entrypoint:
                    init_path = entrypoint
                elif default_cmd:
                    init_path = default_cmd[0]
                else:
                    click.echo(
                        "Error: Image has no ENTRYPOINT/CMD, use --entrypoint to specify init",
                        err=True
                    )
                    sys.exit(2)

                if verbose:
                    click.echo(f"Creating daxfs image for instance {instance_name}...")

                daxfs_image = create_daxfs_image(rootfs_path, instance_name)

                if verbose:
                    click.echo(f"Daxfs image created at phys=0x{daxfs_image.phys_addr:x}, size={daxfs_image.size}")
                    click.echo(f"Entrypoint: {init_path}")

            except DockerError as e:
                click.echo(f"Error: Docker operation failed: {e}", err=True)
                sys.exit(1)
            except DaxfsError as e:
                click.echo(f"Error: Daxfs image creation failed: {e}", err=True)
                sys.exit(1)
            except FileNotFoundError as e:
                click.echo(f"Error: {e}", err=True)
                sys.exit(1)

        elif rootfs_dir:
            from ..daxfs import create_daxfs_image, DaxfsError

            try:
                rootfs_path = Path(rootfs_dir)
                if not rootfs_path.is_dir():
                    click.echo(f"Error: Rootfs directory '{rootfs_dir}' does not exist", err=True)
                    sys.exit(3)

                init_path = entrypoint

                if verbose:
                    click.echo(f"Using rootfs directory: {rootfs_path}")
                    click.echo(f"Creating daxfs image for instance {instance_name}...")

                daxfs_image = create_daxfs_image(str(rootfs_path), instance_name)

                if verbose:
                    click.echo(f"Daxfs image created at phys=0x{daxfs_image.phys_addr:x}, size={daxfs_image.size}")
                    click.echo(f"Entrypoint: {init_path}")

            except DaxfsError as e:
                click.echo(f"Error: Daxfs image creation failed: {e}", err=True)
                sys.exit(1)
            except FileNotFoundError as e:
                click.echo(f"Error: {e}", err=True)
                sys.exit(1)

        elif qcow2:
            from ..bootkernel import BootKernelError
            from ..daxfs import DaxfsError
            from ..loopdev import LoopMountError
            from ..qcow2 import Qcow2Error
            from ..vmimage import DEFAULT_ENTRYPOINT, rootfs_from_qcow2

            init_path = entrypoint or DEFAULT_ENTRYPOINT
            # kerf-init execs it as PID 1 (kerf.init=): one path, no arguments
            if not init_path.startswith("/") or any(c in init_path for c in ' \t\n"'):
                click.echo(
                    "Error: --entrypoint with --qcow2 must be one absolute path "
                    "without arguments",
                    err=True,
                )
                sys.exit(1)

            try:
                if verbose:
                    click.echo(
                        f"Decoding {qcow2_path}, mounting its root filesystem read-only "
                        f"and creating the daxfs image for instance {instance_name}..."
                    )

                from_qcow2 = rootfs_from_qcow2(
                    str(qcow2_path), instance_name, want_kernel=kernel_path is None
                )
                daxfs_image = from_qcow2.daxfs
                kernel_fd = from_qcow2.kernel_fd
                image_kernel_name = from_qcow2.kernel_name

                if verbose:
                    click.echo(f"Daxfs image created at phys=0x{daxfs_image.phys_addr:x}, size={daxfs_image.size}")
                    click.echo(f"Entrypoint: {init_path}")
                    if kernel_fd >= 0:
                        click.echo(f"Kernel taken from the image: /{image_kernel_name}")

            except DaxfsError as e:
                click.echo(f"Error: Daxfs image creation failed: {e}", err=True)
                sys.exit(1)
            except (Qcow2Error, LoopMountError, BootKernelError, VmlinuzError, OSError) as e:
                click.echo(f"Error: {e}", err=True)
                sys.exit(1)

        # Prepare command line
        cmdline_parts = []
        if cmdline:
            cmdline_parts.append(cmdline)

        # Add daxfs root parameters if using daxfs. With an initrd, the
        # kernel does not mount root itself; the initrd is expected to
        # load daxfs, mount it using these same rootflags, and switch_root
        # into it (exec'ing init=, which is kerf-init).
        if daxfs_image:
            from ..daxfs import KERF_INIT_PATH

            cmdline_parts.append("rootfstype=daxfs")
            cmdline_parts.append(f"rootflags=phys=0x{daxfs_image.phys_addr:x},size={daxfs_image.size}")
            cmdline_parts.append(f"init={KERF_INIT_PATH}")
            if qcow2:
                # The image's /etc/fstab names block devices the spawn does
                # not have; systemd ignores it and mounts the root rw
                cmdline_parts.append("rw")
                cmdline_parts.append("fstab=no")
            if init_path and qcow2:
                # An init such as systemd must be PID 1: kerf-init execs it
                cmdline_parts.append(f"kerf.init={init_path}")
            elif init_path:
                # Quote entrypoint if it contains spaces
                if ' ' in init_path:
                    cmdline_parts.append(f'kerf.entrypoint="{init_path}"')
                else:
                    cmdline_parts.append(f"kerf.entrypoint={init_path}")
            if verbose:
                click.echo(f"Daxfs root: rootfstype=daxfs rootflags=phys=0x{daxfs_image.phys_addr:x},size={daxfs_image.size}")
                if init_path:
                    key = "kerf.init" if qcow2 else "kerf.entrypoint"
                    click.echo(f"Entrypoint: {key}={init_path}")

        # Last, so that it wins over anything given above
        required = required_kernel_params(cmdline_parts)
        if required:
            cmdline_parts.extend(required)
            if verbose:
                click.echo(f"Required on this architecture: {' '.join(required)}")

        cmdline_str = " ".join(cmdline_parts)

        if verbose:
            click.echo(f"Command line: {cmdline_str if cmdline_str else '(empty)'}")

        # Open kernel file, unpacking it first if it is compressed: the
        # kexec loaders take an ELF vmlinux or a flat Image only. A kernel
        # taken from a qcow2 image is open already, unpacked and in memory.
        try:
            if kernel_path is not None:
                with open(kernel_path, "rb") as f:
                    kernel_head = f.read(BZIMAGE_HEADER_SIZE)
                kernel_is_bzimage = is_bzimage(kernel_head)
                if kernel_is_bzimage and verbose:
                    click.echo("bzImage detected, extracting embedded vmlinux")
                if is_compressed_image(kernel_head) and verbose:
                    click.echo("Compressed kernel image detected, unpacking it")
                if kernel_is_bzimage and kexec_signatures_enforced():
                    click.echo(
                        "Warning: this host enforces kernel signatures, and a bzImage is "
                        "loaded as its extracted, unsigned vmlinux. Sign it with 'kerf sign'.",
                        err=True,
                    )
                kernel_fd = open_kernel_fd(kernel_path)
            # Read from the image now, for kerf start --lockdown to warn from
            lockdown_lsm = image_supports_lockdown(kernel_fd)
        except VmlinuzError as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(3)
        except OSError as e:
            click.echo(f"Error: Failed to open kernel image: {e}", err=True)
            sys.exit(3)

        # Open initrd file if provided
        initrd_fd = -1
        if initrd_path:
            try:
                # What is in the initramfs is fixed here, and a later
                # kerf start --deny needs kerf-init in it
                initrd_fd = open_initrd_with_kerf_init(initrd_path)
                if verbose:
                    click.echo("Added kerf-init to the initrd")
            except (OSError, InitrdError) as e:
                os.close(kernel_fd)
                click.echo(f"Error: Failed to open initrd image: {e}", err=True)
                sys.exit(3)

        try:
            # Call kexec_file_load syscall
            if verbose:
                click.echo("Calling kexec_file_load syscall...")

            debug = ctx.obj.get("debug", False) if ctx and ctx.obj else False
            flags = KEXEC_FILE_DEBUG if debug else 0
            # The descriptor is a handle only: the image stays loaded without it
            os.close(load_image(instance_id, kernel_fd, initrd_fd, cmdline_str, flags))
            undo.pop_all()

            click.echo("✓ Kernel loaded successfully")

            # Record image provenance for kerf show; the kernel only
            # knows about the loaded segments, not the source file
            rootfs_meta = None
            if image or rootfs_dir or qcow2:
                if image:
                    rootfs_source, rootfs_origin = "docker", str(rootfs_path)
                elif qcow2:
                    rootfs_source, rootfs_origin = "qcow2", str(qcow2_path)
                else:
                    rootfs_source, rootfs_origin = "directory", str(rootfs_path)
                rootfs_meta = {
                    "source": rootfs_source,
                    "image": image,
                    "path": rootfs_origin,
                    "entrypoint": init_path,
                }
                if image_id:
                    rootfs_meta["image_id"] = image_id
                if daxfs_image:
                    rootfs_meta["daxfs"] = {
                        "phys_addr": daxfs_image.phys_addr,
                        "size": daxfs_image.size,
                    }
            try:
                if kernel_path is not None:
                    kernel_meta = inspect_kernel_image(kernel_path)
                else:
                    # The kernel of the image is in memory: read it through
                    # the descriptor and record where it came from instead
                    kernel_meta = inspect_kernel_image(f"/proc/self/fd/{kernel_fd}")
                    kernel_meta["path"] = f"{qcow2_path}:/{image_kernel_name}"
                save_instance_metadata(instance_id, {
                    "kernel": kernel_meta,
                    "initrd": inspect_initrd_image(initrd_path) if initrd_path else None,
                    "rootfs": rootfs_meta,
                    "lockdown_lsm": lockdown_lsm,
                    "loaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                })
            except OSError as e:
                click.echo(f"Warning: Failed to record instance metadata: {e}", err=True)

        except OSError as e:
            click.echo(f"Error: kexec_file_load failed: {e}", err=True)
            if e.errno == errno.EPERM and os.geteuid() == 0:
                click.echo(
                    "Note: Refused by kernel lockdown; the kernel image must be signed "
                    "(see 'kerf sign').", err=True
                )
            elif e.errno == 1:  # EPERM
                click.echo("Note: This operation requires root privileges", err=True)
            elif e.errno == errno.ENODATA:
                click.echo(
                    "Note: The kernel image is not signed and this host requires "
                    "signatures. Sign it with 'kerf sign'.", err=True
                )
            elif e.errno in (errno.ENOKEY, errno.EKEYREJECTED, errno.EKEYEXPIRED,
                             errno.EKEYREVOKED, errno.EBADMSG):
                click.echo(
                    "Note: The kernel signature was rejected. The signing certificate "
                    "must be trusted by this host (for example enrolled as a MOK).", err=True
                )
            elif e.errno == errno.EBUSY:
                note = busy_note(instance_id, instance_name, loading=True)
                click.echo(f"Note: {note}", err=True)
            elif e.errno == 22:  # EINVAL
                click.echo(
                    "Note: Invalid arguments. Check kernel image format and flags.", err=True
                )
            elif e.errno == errno.ENOEXEC:
                click.echo(
                    "Note: the kernel may not be multikernel-capable (no multikernel "
                    "entry point). Pass --kernel with a kernel built with "
                    "CONFIG_MULTIKERNEL; dmesg has details.", err=True
                )
            elif e.errno == errno.EOPNOTSUPP:
                click.echo("Note: not supported by this host; see dmesg.", err=True)
            sys.exit(1)

        finally:
            # Clean up file descriptors
            os.close(kernel_fd)
            if initrd_fd >= 0:
                os.close(initrd_fd)

    except click.ClickException:
        raise
    except Exception as e:
        click.echo(f"Unexpected error: {e}", err=True)
        if verbose:
            import traceback

            traceback.print_exc()
        sys.exit(1)
    finally:
        undo.close()

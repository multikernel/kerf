# Copyright 2026 Saeed Nourian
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
The root filesystem and kernel of a qcow2 VM image, for kerf load --qcow2.

The image is decoded into a temporary raw disk, attached to a loop device
and mounted read-only. While it is mounted, the kernel is opened and the
root filesystem is copied into a daxfs image. Then the image is unmounted,
detached and its temporary files deleted. Nothing is written back to it.
"""

import contextlib
import os
import tempfile
from dataclasses import dataclass
from typing import Generator

from .bootkernel import open_kernel
from .daxfs import DaxfsImage, create_daxfs_image
from .loopdev import MountedImage, mount_image
from .qcow2 import convert_to_raw

# Where the decoded disk goes. It is as big as the data in the image, and
# /tmp is often memory.
WORK_DIR = "/var/lib/kerf"

# A VM image has no Docker-style ENTRYPOINT
DEFAULT_ENTRYPOINT = "/sbin/init"


@dataclass
class Qcow2Rootfs:
    """What kerf load takes from a qcow2 image."""
    daxfs: DaxfsImage
    kernel_fd: int     # in memory; the caller closes it. -1 if none was asked for
    kernel_name: str   # path of that kernel in the image, "" if none was asked for


@contextlib.contextmanager
def mounted_qcow2(path: str) -> Generator[MountedImage, None, None]:
    """Decode a qcow2 image and mount its root filesystem read-only."""
    os.makedirs(WORK_DIR, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="kerf-qcow2-", dir=WORK_DIR) as work:
        raw = os.path.join(work, "disk.raw")
        convert_to_raw(path, raw)
        with contextlib.ExitStack() as stack:
            yield stack.enter_context(mount_image(raw))


def rootfs_from_qcow2(path: str, instance_name: str, want_kernel: bool) -> Qcow2Rootfs:
    """
    Build the daxfs image of an instance from a qcow2 VM image.

    Args:
        path: The qcow2 image
        instance_name: Name of the multikernel instance
        want_kernel: Also open the kernel of the image

    Returns:
        The daxfs image and, if asked for, the open kernel. The caller
        closes the kernel descriptor.

    Raises:
        Qcow2Error, LoopMountError, BootKernelError, VmlinuzError, DaxfsError,
        OSError: The image cannot be decoded, mounted or copied
    """
    kernel_fd, kernel_name = -1, ""
    try:
        with mounted_qcow2(path) as image:
            if want_kernel:
                # Before the unmount: the descriptor is in memory
                kernel_fd, kernel_name = open_kernel(image)
            daxfs = create_daxfs_image(image.root, instance_name)
    except BaseException:
        if kernel_fd >= 0:
            os.close(kernel_fd)
        raise
    return Qcow2Rootfs(daxfs=daxfs, kernel_fd=kernel_fd, kernel_name=kernel_name)

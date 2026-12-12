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
Locating the kernel of a VM image.

The search follows the layouts of the common distributions: the root
filesystem first, then the other partitions of the image, where /boot
often lives. Where several kernels are installed, the highest version
wins.
"""

import contextlib
import glob
import os
import re
from typing import Callable, List, Optional, Tuple

from .exceptions import KerfError
from .loopdev import LoopMountError, MountedImage, mount_device
from .vmlinuz import open_kernel_fd


class BootKernelError(KerfError):
    """Raised when an image holds no kernel."""


# Companions of a kernel that are not kernels themselves
_NOT_KERNELS = (".hmac", ".sig", ".signed", ".old", ".bak")
_NUMBER = re.compile(r"\d+")
_COPY_SIZE = 1 << 20


def kernel_version(release: str) -> Optional[Tuple[int, ...]]:
    """
    Version of a kernel release such as 6.8.0-147-generic, to compare.

    Returns None for what is not an installed kernel: a rescue kernel, a
    file that merely accompanies one, or a name that does not start with
    a version.
    """
    if "rescue" in release or release.endswith(_NOT_KERNELS):
        return None
    if not release[:1].isdigit():
        return None
    return tuple(int(n) for n in _NUMBER.findall(release))


def _modules_release(path: str) -> str:
    """/lib/modules/<release>/vmlinuz"""
    return os.path.basename(os.path.dirname(path))


def _file_release(path: str) -> str:
    """vmlinuz-<release>"""
    name = os.path.basename(path)
    return name[len("vmlinuz-"):] if name.startswith("vmlinuz-") else ""


Layout = Tuple[str, Callable[[str], str]]

# The root filesystem: Fedora and the RHEL family, then Debian and Ubuntu
ROOT_LAYOUTS: List[Layout] = [
    ("lib/modules/*/vmlinuz", _modules_release),
    ("boot/vmlinuz-*", _file_release),
]

# Another partition: /boot is its top level, or the partition holds a tree
BOOT_LAYOUTS: List[Layout] = [
    ("vmlinuz-*", _file_release),
    ("boot/vmlinuz-*", _file_release),
]


def _inside(root: str, path: str) -> bool:
    """Whether path is a file that stays in root once symlinks are followed."""
    real = os.path.realpath(path)
    return os.path.isfile(real) and real.startswith(os.path.realpath(root) + os.sep)


def find_kernel(root: str, layouts: List[Layout]) -> Optional[str]:
    """Highest kernel in the first layout that has one, or None."""
    for pattern, release_of in layouts:
        best_version: Optional[Tuple[int, ...]] = None
        best_path = ""
        for path in glob.glob(os.path.join(glob.escape(root), pattern)):
            version = kernel_version(release_of(path))
            if version is None or not _inside(root, path):
                continue
            if best_version is None or version > best_version:
                best_version, best_path = version, path
        if best_version is not None:
            return best_path
    return None


def _copy_to_memfd(fd: int) -> int:
    memfd = os.memfd_create("kerf-kernel")
    try:
        offset = 0
        while True:
            chunk = os.pread(fd, _COPY_SIZE, offset)
            if not chunk:
                break
            os.write(memfd, chunk)
            offset += len(chunk)
        os.lseek(memfd, 0, os.SEEK_SET)
    except OSError:
        os.close(memfd)
        raise
    return memfd


def _open(path: str, mountpoint: str) -> Tuple[int, str]:
    """Open a kernel so that it stays readable after its mount is gone."""
    fd = open_kernel_fd(path)
    if os.fstat(fd).st_dev != os.stat(mountpoint).st_dev:
        return fd, os.path.relpath(path, mountpoint)
    # Still a file of the image: it would keep the mount busy
    try:
        return _copy_to_memfd(fd), os.path.relpath(path, mountpoint)
    finally:
        os.close(fd)


def open_kernel(image: MountedImage) -> Tuple[int, str]:
    """
    Open the kernel of a mounted image for kexec_file_load.

    Searches the root filesystem, then the other partitions in order,
    skipping those that cannot be mounted, such as a BIOS boot partition.
    Returns a file descriptor and the kernel's path in the image. The
    descriptor is in memory, so the image can be unmounted afterwards; the
    caller closes it.
    """
    path = find_kernel(image.root, ROOT_LAYOUTS)
    if path:
        return _open(path, image.root)

    for _, dev in sorted(image.loop.partitions().items()):
        if dev == image.root_dev:
            continue
        with contextlib.ExitStack() as stack:
            try:
                mnt = stack.enter_context(mount_device(dev))
            except LoopMountError:
                continue
            path = find_kernel(mnt, BOOT_LAYOUTS)
            if path:
                return _open(path, mnt)
    raise BootKernelError("No kernel found in the image")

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
Loop device attach and read-only mount of a raw disk image.

No external commands: loop ioctls through fcntl, mount(2) through ctypes.
"""

import contextlib
import errno
import ctypes
import fcntl
import os
import struct
import tempfile
import time
from dataclasses import dataclass
from typing import Dict, Generator, Optional

from .exceptions import KerfError

LOOP_SET_FD = 0x4C00
LOOP_CLR_FD = 0x4C01
LOOP_SET_STATUS64 = 0x4C04
LOOP_CTL_GET_FREE = 0x4C82

LO_FLAGS_AUTOCLEAR = 4
LO_FLAGS_PARTSCAN = 8

# struct loop_info64 (232 bytes); lo_flags is the ninth field
LOOP_INFO64 = struct.Struct("=QQQQQIIII64s64s32s2Q")

MS_RDONLY = 1
MS_NOSUID = 2
MS_NODEV = 4
MS_NOEXEC = 8
MNT_DETACH = 2

# Journal replay needs a writable device, so skip it on read-only mounts.
_MOUNT_OPTS = {"ext4": b"noload", "xfs": b"norecovery,nouuid", "btrfs": None, "vfat": None}


class LoopMountError(KerfError):
    """Raised when a loop device cannot be attached or a filesystem mounted."""


def _get_libc():
    """Get libc with errno support."""
    return ctypes.CDLL(None, use_errno=True)


def probe_fstype(device: str) -> Optional[str]:
    """Identify a filesystem from its superblock magic."""
    with open(device, "rb") as f:
        f.seek(1024)
        if f.read(1024)[56:58] == b"\x53\xef":
            return "ext4"          # ext2/3/4 all mount through the ext4 driver
        f.seek(0)
        head = f.read(512)
        if head[:4] == b"XFSB":
            return "xfs"
        if head[510:512] == b"\x55\xaa" and (
            head[82:87] == b"FAT32" or head[54:59] in (b"FAT16", b"FAT12")
        ):
            return "vfat"
        f.seek(0x10040)
        if f.read(8) == b"_BHRfS_M":
            return "btrfs"
    return None


def mount_readonly(source: str, target: str, fstype: str) -> None:
    """Mount a block device read-only, without suid, devices or exec."""
    libc = _get_libc()
    libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
                           ctypes.c_ulong, ctypes.c_char_p]
    libc.mount.restype = ctypes.c_int
    flags = MS_RDONLY | MS_NOSUID | MS_NODEV | MS_NOEXEC
    ret = libc.mount(source.encode(), target.encode(), fstype.encode(),
                     flags, _MOUNT_OPTS.get(fstype))
    if ret < 0:
        err = ctypes.get_errno()
        raise LoopMountError(
            f"Failed to mount {source} ({fstype}) on {target}: {os.strerror(err)}")


def umount(target: str, flags: int = 0) -> None:
    """Unmount target; MNT_DETACH detaches it lazily if it is busy."""
    libc = _get_libc()
    libc.umount2.argtypes = [ctypes.c_char_p, ctypes.c_int]
    if libc.umount2(target.encode(), flags) < 0:
        err = ctypes.get_errno()
        raise LoopMountError(f"Failed to unmount {target}: {os.strerror(err)}")


def _release(target: str) -> None:
    """Unmount target, lazily if something still holds it."""
    try:
        umount(target)
    except LoopMountError:
        umount(target, MNT_DETACH)


@contextlib.contextmanager
def mount_device(dev: str, fstype: Optional[str] = None) -> Generator[str, None, None]:
    """Mount a block device read-only on a temporary directory; yield the path."""
    fstype = fstype or probe_fstype(dev)
    if fstype not in _MOUNT_OPTS:
        raise LoopMountError(f"Unsupported filesystem on {dev}")
    with tempfile.TemporaryDirectory(prefix="kerf-qcow2-") as mnt:
        mount_readonly(dev, mnt, fstype)
        try:
            yield mnt
        finally:
            _release(mnt)


class LoopDevice:
    """Read-only loop device with partition scanning. Use as a context manager."""

    def __init__(self, path: str):
        self.backing = path
        self.path = ""
        self._fd = -1

    def __enter__(self) -> "LoopDevice":
        try:
            backing_fd = os.open(self.backing, os.O_RDONLY | os.O_CLOEXEC)
        except OSError as e:
            raise LoopMountError(f"Cannot open {self.backing}: {e}") from e
        try:
            ctl = os.open("/dev/loop-control", os.O_RDWR | os.O_CLOEXEC)
        except OSError as e:
            os.close(backing_fd)
            raise LoopMountError(f"Cannot open /dev/loop-control (root needed?): {e}") from e
        try:
            for _ in range(10):  # another process may take the device first
                try:
                    num = fcntl.ioctl(ctl, LOOP_CTL_GET_FREE)
                    dev = f"/dev/loop{num}"
                    fd = os.open(dev, os.O_RDWR | os.O_CLOEXEC)
                except OSError as e:
                    raise LoopMountError(f"Cannot get a loop device: {e}") from e
                try:
                    fcntl.ioctl(fd, LOOP_SET_FD, backing_fd)
                except OSError as e:
                    os.close(fd)
                    if e.errno == errno.EBUSY:
                        continue
                    raise LoopMountError(f"LOOP_SET_FD failed: {e}") from e
                self._fd, self.path = fd, dev
                break
            else:
                raise LoopMountError("No free loop device")
        finally:
            os.close(ctl)
            os.close(backing_fd)  # the loop device holds its own reference

        info = LOOP_INFO64.pack(
            0, 0, 0, 0, 0, 0, 0, 0,
            LO_FLAGS_AUTOCLEAR | LO_FLAGS_PARTSCAN,
            self.backing.encode()[:63], b"", b"", 0, 0)
        try:
            fcntl.ioctl(self._fd, LOOP_SET_STATUS64, info)
        except OSError as e:
            self.close()
            raise LoopMountError(f"LOOP_SET_STATUS64 failed: {e}") from e
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self._fd >= 0:
            try:
                fcntl.ioctl(self._fd, LOOP_CLR_FD)
            except OSError:
                pass  # autoclear detaches it when the last reference drops
            os.close(self._fd)
            self._fd = -1

    def partitions(self, timeout: float = 2.0) -> Dict[int, str]:
        """Map partition number to device node; empty for an unpartitioned image."""
        base = os.path.basename(self.path)
        try:
            entries = os.listdir(f"/sys/block/{base}")
        except FileNotFoundError:
            return {}
        prefix = base + "p"
        parts = {int(n[len(prefix):]): f"/dev/{n}"
                 for n in entries if n.startswith(prefix) and n[len(prefix):].isdigit()}
        deadline = time.monotonic() + timeout
        for dev in parts.values():  # nodes appear asynchronously through devtmpfs
            while not os.path.exists(dev):
                if time.monotonic() > deadline:
                    raise LoopMountError(f"{dev} did not appear")
                time.sleep(0.05)
        return dict(sorted(parts.items()))


def _size(dev: str) -> int:
    with open(f"/sys/class/block/{os.path.basename(dev)}/size", encoding="utf-8") as f:
        return int(f.read())


@dataclass
class MountedImage:
    """A mounted raw disk image."""
    root: str          # mountpoint of the root filesystem
    root_dev: str      # device node holding it
    loop: LoopDevice   # still attached; loop.partitions() lists the others


@contextlib.contextmanager
def mount_image(
    raw_path: str, partition: Optional[int] = None
) -> Generator[MountedImage, None, None]:
    """Attach a raw disk image and mount its root filesystem read-only.

    Without `partition`, the largest partition with a supported filesystem
    and an /etc directory is used. `partition` is the partition number as
    fdisk shows it. The image is unmounted and the loop device detached on
    exit.
    """
    with contextlib.ExitStack() as stack:
        loop = stack.enter_context(LoopDevice(raw_path))
        parts = loop.partitions() or {1: loop.path}
        if partition is not None:
            if partition not in parts:
                raise LoopMountError(
                    f"Image has no partition {partition} (found {sorted(parts)})")
            cands = [parts[partition]]
        else:
            cands = sorted(parts.values(), key=_size, reverse=True)

        for dev in cands:
            with contextlib.ExitStack() as attempt:
                try:
                    mnt = attempt.enter_context(mount_device(dev))
                except LoopMountError:
                    if partition is not None:
                        raise
                    continue
                if partition is None and not os.path.isdir(os.path.join(mnt, "etc")):
                    continue
                stack.push(attempt.pop_all())  # keep it mounted until the image closes
            yield MountedImage(mnt, dev, loop)
            return
        raise LoopMountError("No root filesystem found in image")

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
Compressed kernel image (vmlinuz) detection and unpacking.

On x86 the bzImage payload is the original ELF vmlinux, stripped but
otherwise intact (arch/x86/boot/compressed/Makefile uses plain objcopy,
not -O binary), so decompressing it yields an image the kexec ELF
loader accepts directly. This is the same trick the kernel's own
scripts/extract-vmlinux relies on.

On arm64 and RISC-V the installed kernel is a flat Image compressed as a
whole, and unpacking it yields the Image the kexec loader takes.
"""

import bz2
import io
import importlib
import lzma
import os
import struct
import zlib

from .exceptions import KerfError


class VmlinuzError(KerfError):
    """Raised when a bzImage cannot be parsed or its payload extracted."""


ELF_MAGIC = b"\x7fELF"

# x86 boot protocol setup header fields (Documentation/arch/x86/boot.rst)
BZIMAGE_SETUP_SECTS = 0x1F1
BZIMAGE_MAGIC = 0x202
BZIMAGE_VERSION = 0x206
BZIMAGE_PAYLOAD_OFFSET = 0x248
BZIMAGE_PAYLOAD_LENGTH = 0x24C
BZIMAGE_HEADER_SIZE = 0x250

# arm64 and RISC-V boot a flat Image; both keep a magic at this offset of
# its header (Documentation/arch/{arm64/booting,riscv/boot-image-header}.rst)
IMAGE_MAGIC_OFFSET = 56
IMAGE_MAGICS = (b"ARM\x64", b"RSC\x05")
IMAGE_HEADER_SIZE = 64

LZ4_LEGACY_MAGIC = b"\x02\x21\x4c\x18"
# A legacy LZ4 block holds at most this much data
LZ4_LEGACY_BLOCK_SIZE = 8 << 20

# Chunk size when copying a kernel into memory
_COPY_SIZE = 1 << 20

# Upper bound on the size of a kernel and of what it decompresses to
_MAX_DECOMPRESSED = 512 << 20


def _bounded(d, payload: bytes, limit: int) -> bytes:
    """
    Decompress with an output limit.

    The decompressor stops silently at max_length, so one extra byte is
    requested: getting it proves the stream held more than limit bytes.
    """
    out = d.decompress(payload, limit + 1)
    if len(out) > limit:
        raise VmlinuzError(f"decompressed kernel is larger than {limit} bytes")
    return out


def is_bzimage(data: bytes) -> bool:
    """Check for the x86 boot protocol magic in a kernel image."""
    return data[BZIMAGE_MAGIC:BZIMAGE_MAGIC + 4] == b"HdrS"


def is_flat_image(data: bytes) -> bool:
    """Check for the header of an arm64 or RISC-V Image."""
    return data[IMAGE_MAGIC_OFFSET:IMAGE_MAGIC_OFFSET + 4] in IMAGE_MAGICS


def is_compressed_image(data: bytes) -> bool:
    """
    Check for a kernel compressed as one file.

    That is how arm64 and RISC-V install theirs: /boot/vmlinuz is Image.gz
    there, for a boot loader to unpack, and nothing in the kernel does.
    """
    if data.startswith(ELF_MAGIC) or is_bzimage(data) or is_flat_image(data):
        return False
    return compression_format(data) is not None


def _gunzip(payload: bytes, limit: int) -> bytes:
    return _bounded(zlib.decompressobj(zlib.MAX_WBITS | 16), payload, limit)


def _unxz(payload: bytes, limit: int) -> bytes:
    return _bounded(lzma.LZMADecompressor(format=lzma.FORMAT_XZ), payload, limit)


def _unlzma(payload: bytes, limit: int) -> bytes:
    return _bounded(lzma.LZMADecompressor(format=lzma.FORMAT_ALONE), payload, limit)


def _bunzip2(payload: bytes, limit: int) -> bytes:
    return _bounded(bz2.BZ2Decompressor(), payload, limit)


def _codec(module: str):
    """Import a compression library that only some kernels need."""
    try:
        return importlib.import_module(module)
    except ImportError:
        raise VmlinuzError(
            f"the Python module '{module.partition('.')[0]}' is required to decompress this kernel"
        ) from None


# The decompressors stop at the end of the compressed stream, which the
# kernel build follows with the size of the vmlinux


def _unzstd(payload: bytes, limit: int) -> bytes:
    zstandard = _codec("zstandard")
    try:
        with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(payload)) as r:
            out = r.read(limit + 1)
        if len(out) > limit:
            raise VmlinuzError(f"decompressed kernel is larger than {limit} bytes")
        return out
    except zstandard.ZstdError as e:
        raise VmlinuzError(f"kernel payload decompression failed: {e}") from e


def _unlz4_legacy(payload: bytes, limit: int) -> bytes:
    """Decompress the legacy LZ4 format, the one the kernel build uses (lz4 -l)."""
    block = _codec("lz4.block")
    vmlinux = []
    offset = len(LZ4_LEGACY_MAGIC)
    total = 0
    while offset + 4 <= len(payload):
        size = struct.unpack_from("<I", payload, offset)[0]
        offset += 4
        # The appended vmlinux size reads as a block that the payload has no room for.
        if not 0 < size <= len(payload) - offset:
            break
        try:
            chunk = block.decompress(
                payload[offset:offset + size], uncompressed_size=LZ4_LEGACY_BLOCK_SIZE
            )
        except block.LZ4BlockError as e:
            raise VmlinuzError(f"kernel payload decompression failed: {e}") from e
        total += len(chunk)
        if total > limit:
            raise VmlinuzError(f"decompressed kernel is larger than {limit} bytes")
        vmlinux.append(chunk)
        offset += size
    return b"".join(vmlinux)


def _unlz4_frame(payload: bytes, limit: int) -> bytes:
    frame = _codec("lz4.frame")
    try:
        out = frame.LZ4FrameDecompressor().decompress(payload, max_length=limit + 1)
    except RuntimeError as e:
        raise VmlinuzError(f"kernel payload decompression failed: {e}") from e
    if len(out) > limit:
        raise VmlinuzError(f"decompressed kernel is larger than {limit} bytes")
    return out


_DECOMPRESSORS = [
    (b"\x1f\x8b", "gzip", _gunzip),
    (b"\xfd7zXZ\x00", "xz", _unxz),
    (b"BZh", "bzip2", _bunzip2),
    (b"\x28\xb5\x2f\xfd", "zstd", _unzstd),
    (LZ4_LEGACY_MAGIC, "lz4", _unlz4_legacy),
    (b"\x04\x22\x4d\x18", "lz4", _unlz4_frame),
    (b"\x5d\x00", "lzma", _unlzma),
]


def compression_format(data: bytes) -> "str | None":
    """Compression format name from a buffer's leading magic, or None."""
    for magic, name, _ in _DECOMPRESSORS:
        if data.startswith(magic):
            return name
    if data.startswith(b"\x89LZO"):
        return "lzo"
    return None


def payload_compression(data: bytes) -> "str | None":
    """Compression format name of a bzImage payload, or None if unknown."""
    return compression_format(_locate_payload(data))


def _decompress(payload: bytes, limit: int = _MAX_DECOMPRESSED) -> bytes:
    for magic, _, decompress in _DECOMPRESSORS:
        if payload.startswith(magic):
            try:
                return decompress(payload, limit)
            except (OSError, EOFError, zlib.error, lzma.LZMAError) as e:
                raise VmlinuzError(f"kernel payload decompression failed: {e}") from e
    if payload.startswith(b"\x89LZO"):
        raise VmlinuzError("LZO kernel compression is not supported")
    raise VmlinuzError(
        f"unknown kernel compression format (payload magic {payload[:4].hex()})"
    )


def _elf_size(data: bytes) -> int:
    """Size of the ELF image, excluding anything appended after it."""
    if data[4:6] != b"\x02\x01":
        raise VmlinuzError("embedded vmlinux is not a little-endian ELF64 image")
    e_phoff, e_shoff = struct.unpack_from("<QQ", data, 32)
    e_phentsize, e_phnum, e_shentsize, e_shnum = struct.unpack_from("<HHHH", data, 54)
    end = max(64, e_phoff + e_phentsize * e_phnum, e_shoff + e_shentsize * e_shnum)
    for i in range(e_phnum):
        p_offset, _, _, p_filesz = struct.unpack_from(
            "<QQQQ", data, e_phoff + i * e_phentsize + 8
        )
        end = max(end, p_offset + p_filesz)
    return min(end, len(data))


def _locate_payload(data: bytes) -> bytes:
    """Locate the compressed payload inside a bzImage."""
    if not is_bzimage(data):
        raise VmlinuzError("not a bzImage (missing HdrS boot protocol magic)")

    version = struct.unpack_from("<H", data, BZIMAGE_VERSION)[0]
    if version < 0x0208:
        raise VmlinuzError(
            f"boot protocol {version >> 8}.{version & 0xFF:02d} is too old "
            "(payload location fields require >= 2.08)"
        )

    setup_sects = data[BZIMAGE_SETUP_SECTS] or 4
    payload_offset, payload_length = struct.unpack_from(
        "<II", data, BZIMAGE_PAYLOAD_OFFSET
    )
    start = (setup_sects + 1) * 512 + payload_offset
    payload = data[start:start + payload_length]
    if len(payload) < payload_length:
        raise VmlinuzError("bzImage is truncated (payload extends past end of file)")
    return payload


def extract_vmlinux(data: bytes, limit: int = _MAX_DECOMPRESSED) -> bytes:
    """Extract the embedded ELF vmlinux from a bzImage."""
    vmlinux = _decompress(_locate_payload(data), limit)
    if not vmlinux.startswith(ELF_MAGIC):
        raise VmlinuzError("decompressed payload is not an ELF image")

    # Relocatable kernels have the relocation table appended after the
    # ELF image; drop it in case the kernel-side loader is strict
    return vmlinux[:_elf_size(vmlinux)]


def decompress_image(data: bytes, limit: int = _MAX_DECOMPRESSED) -> bytes:
    """Unpack a kernel compressed as one file, such as Image.gz."""
    return _decompress(data, limit)


def copy_to_memfd(fd: int, limit: int) -> int:
    """
    Copy a file into an anonymous in-memory file and return that.

    Raises:
        VmlinuzError: The file cannot be read, or is longer than limit bytes
    """
    memfd = os.memfd_create("kerf-kernel")
    try:
        offset = 0
        while True:
            chunk = os.pread(fd, _COPY_SIZE, offset)
            if not chunk:
                break
            offset += len(chunk)
            if offset > limit:
                raise VmlinuzError(f"kernel is larger than {limit} bytes")
            view = memoryview(chunk)
            while view:
                view = view[os.write(memfd, view):]
        os.lseek(memfd, 0, os.SEEK_SET)
    except OSError as e:
        os.close(memfd)
        raise VmlinuzError(f"Cannot read the kernel: {e}") from e
    except BaseException:
        os.close(memfd)
        raise
    return memfd


def open_kernel_fd(path, in_memory: bool = False, limit: int = _MAX_DECOMPRESSED) -> int:
    """
    Open a kernel image for kexec_file_load.

    An ELF vmlinux or a flat Image is opened directly. A bzImage is
    decompressed and the embedded vmlinux is returned as an anonymous
    in-memory file, and so is what a compressed Image unpacks to.

    With in_memory, a kernel that would be opened directly is copied into
    an anonymous in-memory file too (at most limit bytes of it), so the
    descriptor does not keep the file's filesystem busy.
    """
    with open(path, "rb") as f:
        head = f.read(BZIMAGE_HEADER_SIZE)
        if is_bzimage(head):
            unpack = extract_vmlinux
        elif is_compressed_image(head):
            unpack = decompress_image
        else:
            fd = os.open(str(path), os.O_RDONLY)
            if not in_memory:
                return fd
            try:
                return copy_to_memfd(fd, limit)
            finally:
                os.close(fd)
        data = head + f.read(limit + 1)
        if len(data) > limit:
            raise VmlinuzError(f"kernel is larger than {limit} bytes")

    vmlinux = unpack(data, limit)
    memfd = os.memfd_create("kerf-vmlinux")
    try:
        os.write(memfd, vmlinux)
        os.lseek(memfd, 0, os.SEEK_SET)
    except OSError:
        os.close(memfd)
        raise
    return memfd

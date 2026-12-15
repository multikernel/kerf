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
Tests for bzImage (vmlinuz) detection and vmlinux extraction.
"""

import gzip
import lzma
import os
import struct

import pytest

from kerf.vmlinuz import (
    LZ4_LEGACY_BLOCK_SIZE,
    LZ4_LEGACY_MAGIC,
    VmlinuzError,
    decompress_image,
    extract_vmlinux,
    is_bzimage,
    is_compressed_image,
    open_kernel_fd,
)


def make_flat_image(magic: bytes = b"RSC\x05") -> bytes:
    """Build a flat Image: a 64-byte header with the magic at offset 56."""
    return b"MZ" + bytes(54) + magic + bytes(4) + b"Linux version 7.0.0-test\n"


def make_elf64(body: bytes = b"kernel code segment") -> bytes:
    """Build a minimal ELF64 image with one program header."""
    ehdr_size = 64
    phdr_size = 56
    p_offset = ehdr_size + phdr_size

    ehdr = struct.pack(
        "<4sBBBBB7xHHIQQQIHHHHHH",
        b"\x7fELF",  # magic
        2,  # ELFCLASS64
        1,  # ELFDATA2LSB
        1,  # EV_CURRENT
        0,  # ELFOSABI_NONE
        0,  # ABI version
        2,  # ET_EXEC
        0x3E,  # EM_X86_64
        1,  # e_version
        0xFFFFFFFF81000000,  # e_entry
        ehdr_size,  # e_phoff
        0,  # e_shoff
        0,  # e_flags
        ehdr_size,  # e_ehsize
        phdr_size,  # e_phentsize
        1,  # e_phnum
        0,  # e_shentsize
        0,  # e_shnum
        0,  # e_shstrndx
    )
    phdr = struct.pack(
        "<IIQQQQQQ",
        1,  # PT_LOAD
        5,  # PF_R | PF_X
        p_offset,  # p_offset
        0xFFFFFFFF81000000,  # p_vaddr
        0x1000000,  # p_paddr
        len(body),  # p_filesz
        len(body),  # p_memsz
        0x200000,  # p_align
    )
    return ehdr + phdr + body


def make_bzimage(
    payload: bytes,
    setup_sects: int = 4,
    version: int = 0x020F,
    version_string: str = None,
) -> bytes:
    """Build a minimal bzImage wrapping the given compressed payload."""
    header = bytearray(512 * ((setup_sects or 4) + 1))
    header[0x1F1] = setup_sects
    header[0x202:0x206] = b"HdrS"
    struct.pack_into("<H", header, 0x206, version)
    struct.pack_into("<I", header, 0x248, 0)  # payload_offset
    struct.pack_into("<I", header, 0x24C, len(payload))  # payload_length
    if version_string is not None:
        # kernel_version holds a pointer to the string, less 0x200
        ptr = 0x300
        struct.pack_into("<H", header, 0x20E, ptr)
        encoded = version_string.encode("ascii") + b"\x00"
        header[ptr + 0x200:ptr + 0x200 + len(encoded)] = encoded
    return bytes(header) + payload


class TestIsBzimage:
    def test_detects_bzimage_magic(self):
        data = make_bzimage(b"\x00" * 16)
        assert is_bzimage(data) is True

    def test_rejects_elf(self):
        assert is_bzimage(make_elf64()) is False

    def test_rejects_short_file(self):
        assert is_bzimage(b"\x7fELF") is False


class TestExtractVmlinux:
    def test_extracts_gzip_payload(self):
        elf = make_elf64()
        data = make_bzimage(gzip.compress(elf))
        assert extract_vmlinux(data) == elf

    def test_extracts_xz_payload(self):
        elf = make_elf64()
        # Kernel build appends the uncompressed size after the xz stream
        payload = lzma.compress(elf, format=lzma.FORMAT_XZ) + struct.pack("<I", len(elf))
        data = make_bzimage(payload)
        assert extract_vmlinux(data) == elf

    def test_extracts_lzma_payload(self):
        elf = make_elf64()
        payload = lzma.compress(elf, format=lzma.FORMAT_ALONE) + struct.pack("<I", len(elf))
        data = make_bzimage(payload)
        assert extract_vmlinux(data) == elf

    def test_extracts_bzip2_payload(self):
        import bz2

        elf = make_elf64()
        payload = bz2.compress(elf) + struct.pack("<I", len(elf))
        data = make_bzimage(payload)
        assert extract_vmlinux(data) == elf

    def test_extracts_zstd_payload(self):
        zstandard = pytest.importorskip("zstandard")
        elf = make_elf64()
        payload = zstandard.ZstdCompressor().compress(elf) + struct.pack("<I", len(elf))
        data = make_bzimage(payload)
        assert extract_vmlinux(data) == elf

    def test_extracts_lz4_payload(self):
        block = pytest.importorskip("lz4.block")
        # More than one block of the legacy format, which is what lz4 -l writes
        elf = make_elf64(os.urandom(64) * (LZ4_LEGACY_BLOCK_SIZE // 64) + b"second block")
        blocks = [
            block.compress(elf[offset:offset + LZ4_LEGACY_BLOCK_SIZE], store_size=False)
            for offset in range(0, len(elf), LZ4_LEGACY_BLOCK_SIZE)
        ]
        assert len(blocks) == 2
        payload = LZ4_LEGACY_MAGIC + b"".join(
            struct.pack("<I", len(compressed)) + compressed for compressed in blocks
        ) + struct.pack("<I", len(elf))
        data = make_bzimage(payload)
        assert extract_vmlinux(data) == elf

    def test_extracts_lz4_frame_payload(self):
        frame = pytest.importorskip("lz4.frame")
        elf = make_elf64()
        payload = frame.compress(elf) + struct.pack("<I", len(elf))
        data = make_bzimage(payload)
        assert extract_vmlinux(data) == elf

    def test_rejects_corrupt_lz4_payload(self):
        pytest.importorskip("lz4.block")
        payload = LZ4_LEGACY_MAGIC + struct.pack("<I", 8) + b"\xff" * 8 + struct.pack("<I", 64)
        with pytest.raises(VmlinuzError, match="decompression failed"):
            extract_vmlinux(make_bzimage(payload))

    @pytest.mark.parametrize("magic, module", [
        (b"\x28\xb5\x2f\xfd", "zstandard"),
        (LZ4_LEGACY_MAGIC, "lz4"),
        (b"\x04\x22\x4d\x18", "lz4"),
    ])
    def test_names_the_module_a_kernel_needs(self, monkeypatch, magic, module):
        def missing(name):
            raise ImportError(name)

        monkeypatch.setattr("importlib.import_module", missing)
        with pytest.raises(VmlinuzError, match=f"Python module '{module}' is required"):
            extract_vmlinux(make_bzimage(magic + b"payload"))

    def test_truncates_trailing_relocations(self):
        elf = make_elf64()
        data = make_bzimage(gzip.compress(elf + b"RELOCATION-TABLE" * 8))
        assert extract_vmlinux(data) == elf

    def test_setup_sects_zero_defaults_to_four(self):
        elf = make_elf64()
        data = make_bzimage(gzip.compress(elf), setup_sects=0)
        # setup_sects=0 means 4 per the boot protocol, so the header
        # area is identical to the setup_sects=4 layout
        assert extract_vmlinux(data) == elf

    def test_rejects_unknown_compression(self):
        data = make_bzimage(b"\x00\x01\x02\x03 not compressed data")
        with pytest.raises(VmlinuzError, match="compression"):
            extract_vmlinux(data)

    def test_rejects_old_boot_protocol(self):
        data = make_bzimage(gzip.compress(make_elf64()), version=0x0207)
        with pytest.raises(VmlinuzError, match="boot protocol"):
            extract_vmlinux(data)

    def test_rejects_non_elf_payload(self):
        data = make_bzimage(gzip.compress(b"this is not an ELF image"))
        with pytest.raises(VmlinuzError, match="ELF"):
            extract_vmlinux(data)

    def test_rejects_non_bzimage(self):
        with pytest.raises(VmlinuzError, match="bzImage"):
            extract_vmlinux(make_elf64())

    def test_rejects_oversized_payload(self):
        # A few KB of gzip that unpacks to far more than the limit
        bomb = gzip.compress(bytes(4 << 20))
        with pytest.raises(VmlinuzError, match="larger than"):
            extract_vmlinux(make_bzimage(bomb), limit=1 << 20)


class TestOpenKernelFd:
    def test_elf_file_passthrough(self, tmp_path):
        elf = make_elf64()
        path = tmp_path / "vmlinux"
        path.write_bytes(elf)

        fd = open_kernel_fd(path)
        try:
            assert os.read(fd, len(elf) + 1) == elf
        finally:
            os.close(fd)

    def test_bzimage_is_extracted_to_memfd(self, tmp_path):
        elf = make_elf64()
        path = tmp_path / "vmlinuz"
        path.write_bytes(make_bzimage(gzip.compress(elf)))

        fd = open_kernel_fd(path)
        try:
            assert os.read(fd, len(elf) + 1) == elf
        finally:
            os.close(fd)

    def test_compressed_image_is_unpacked_to_memfd(self, tmp_path):
        image = make_flat_image()
        path = tmp_path / "vmlinuz"
        path.write_bytes(gzip.compress(image))

        fd = open_kernel_fd(path)
        try:
            assert os.read(fd, len(image) + 1) == image
        finally:
            os.close(fd)

    def test_oversized_decompression_is_rejected(self, tmp_path):
        path = tmp_path / "vmlinuz"
        path.write_bytes(gzip.compress(bytes(4 << 20)))

        with pytest.raises(VmlinuzError, match="larger than"):
            open_kernel_fd(path, in_memory=True, limit=1 << 20)

    def test_flat_image_passthrough(self, tmp_path):
        # A RISC-V Image without EFI begins with a jump; what follows it
        # here would read as the 2-byte lzma magic at offset 0 otherwise
        image = b"\x5d\x00" + make_flat_image()[2:]
        path = tmp_path / "Image"
        path.write_bytes(image)

        fd = open_kernel_fd(path)
        try:
            assert os.read(fd, len(image) + 1) == image
        finally:
            os.close(fd)


class TestDecompressImage:
    def test_unpacks_gzip_image(self):
        image = make_flat_image()
        assert decompress_image(gzip.compress(image)) == image

    def test_rejects_oversized_output(self):
        bomb = gzip.compress(bytes(4 << 20))
        with pytest.raises(VmlinuzError, match="larger than"):
            decompress_image(bomb, limit=1 << 20)

    def test_accepts_output_of_exactly_the_limit(self):
        image = make_flat_image()
        assert decompress_image(gzip.compress(image), limit=len(image)) == image


class TestIsCompressedImage:
    def test_detects_gzip_image(self):
        assert is_compressed_image(gzip.compress(make_flat_image()))

    def test_rejects_what_needs_no_unpacking(self):
        assert not is_compressed_image(make_elf64())
        assert not is_compressed_image(make_flat_image())
        assert not is_compressed_image(make_bzimage(gzip.compress(make_elf64())))


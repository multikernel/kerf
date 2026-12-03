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
Tests for qcow2 image decoding.
"""

import random
import struct
import zlib

import pytest

from kerf.qcow2 import (
    COMPRESSION_DEFLATE,
    QCOW2_MAGIC,
    Qcow2Error,
    convert_to_raw,
    parse_header,
)

# First 112 bytes of `qemu-img create -f qcow2 demo.qcow2 1G`
REAL_HEADER = bytes.fromhex("""
    514649fb 00000003 00000000 00000000
    00000000 00000010 00000000 40000000
    00000000 00000002 00000000 00030000
    00000000 00010000 00000001 00000000
    00000000 00000000 00000000 00000000
    00000000 00000000 00000000 00000000
    00000004 00000070 00000000 00000000
""")
FILE_SIZE = 197120  # file length reported by qemu-img info

CS = 1 << 16
PATTERN = bytes(range(256)) * (CS // 256)
SIZE = 4 * CS + 100  # five clusters, the last one partial


def patched(offset, value, data=REAL_HEADER):
    """Return the image bytes with value written at offset."""
    buf = bytearray(data)
    buf[offset:offset + len(value)] = value
    return bytes(buf)


def test_parses_real_header():
    header = parse_header(REAL_HEADER, FILE_SIZE)
    assert header.version == 3
    assert header.cluster_bits == 16
    assert header.cluster_size == 65536
    assert header.size == 1 << 30
    assert header.l1_size == 2
    assert header.l1_table_offset == 0x30000
    assert header.compression_type == COMPRESSION_DEFLATE


def test_parses_version_2_header():
    header = parse_header(patched(7, b"\x02")[:72], FILE_SIZE)
    assert header.version == 2
    assert header.compression_type == COMPRESSION_DEFLATE


@pytest.mark.parametrize("data, message", [
    (b"\0" * 10, "too small"),
    (patched(0, b"XXXX"), "magic"),
    (patched(7, b"\x04"), "version"),
    (patched(23, b"\x08"), "cluster size"),
    (patched(15, b"\x01"), "backing"),
    (patched(35, b"\x01"), "encryption"),
    (patched(79, b"\x02"), "corrupt"),
    (patched(79, b"\x04"), "external data"),
    (patched(79, b"\x10"), "extended L2"),
    (patched(79, b"\x20"), "unknown incompatible"),
    (patched(39, b"\x01"), "L1 table size"),
])
def test_rejects_unsupported_or_malformed(data, message):
    with pytest.raises(Qcow2Error, match=message):
        parse_header(data, FILE_SIZE)


def test_rejects_l1_table_outside_file():
    with pytest.raises(Qcow2Error, match="L1 table lies"):
        parse_header(REAL_HEADER, 100000)


def zstd_compress(data):
    """Compress one cluster with zstd, skipping the test without the module."""
    zstandard = pytest.importorskip("zstandard")
    return zstandard.ZstdCompressor().compress(data)


def build_qcow2(size, clusters, cluster_bits=16):
    """
    Build a qcow2 image in memory.

    clusters maps a guest cluster index to (kind, payload), kind being
    "data", "zero" (preallocated, flagged as zeros), "deflate" or "zstd"
    (payload is compressed here), "compressed" (payload is stored as
    given, to make corrupt images), "outside" (an offset beyond the end
    of the file) or "misaligned" (an offset that is not cluster aligned).
    """
    cs = 1 << cluster_bits
    per_l2 = cs // 8
    l1_size = -(-(-(-size // cs)) // per_l2)
    img = bytearray(2 * cs)  # header cluster, then the L1 table

    def alloc(data):
        offset = len(img)
        img.extend(data.ljust(cs, b"\0"))
        return offset

    l2_tables = {}
    for index, (kind, payload) in sorted(clusters.items()):
        table = l2_tables.setdefault(index // per_l2, [0] * per_l2)
        slot = index % per_l2
        if kind == "data":
            table[slot] = alloc(payload)
        elif kind == "zero":
            table[slot] = alloc(b"\xcd" * cs) | 1  # preallocated, reads as zeros
        elif kind == "outside":
            table[slot] = 1 << 40  # aligned, but far beyond the end of the file
        elif kind == "misaligned":
            table[slot] = cs + 512  # inside the file, not cluster aligned
        else:
            if kind == "deflate":
                comp = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
                payload = comp.compress(payload) + comp.flush()
            elif kind == "zstd":
                payload = zstd_compress(payload)
            assert len(payload) <= cs
            shift = 62 - (cluster_bits - 8)
            extra = (len(payload) - 1) // 512
            table[slot] = alloc(payload) | (extra << shift) | (1 << 62)

    l1_table = [0] * l1_size
    for l1_index, table in l2_tables.items():
        l1_table[l1_index] = alloc(struct.pack(f">{per_l2}Q", *table)) | (1 << 63)
    struct.pack_into(f">{l1_size}Q", img, cs, *l1_table)

    header = struct.pack(
        ">4sIQIIQIIQQIIQQQQII",
        QCOW2_MAGIC, 3, 0, 0, cluster_bits, size, 0, l1_size, cs,
        0, 0, 0, 0,   # refcount table offset/clusters, snapshots count/offset
        0, 0, 0, 4, 112,  # feature bitmasks, refcount_order, header_length
    )
    img[:len(header)] = header
    if any(kind == "zstd" for kind, _ in clusters.values()):
        struct.pack_into(">Q", img, 72, 1 << 3)  # incompatible: compression type
        img[104] = 1  # compression_type = zstd
    return bytes(img)


def expected_raw(size, clusters, cluster_bits=16):
    """Return the raw disk that build_qcow2 should decode to."""
    cs = 1 << cluster_bits
    raw = bytearray(size)
    for index, (kind, payload) in clusters.items():
        if kind in ("zero", "compressed", "outside", "misaligned"):
            continue
        start = index * cs
        chunk = payload[:size - start]
        raw[start:start + len(chunk)] = chunk
    return bytes(raw)


def convert(tmp_path, image):
    """Write image to disk and decode it, returning the size and the raw file."""
    src = tmp_path / "disk.qcow2"
    src.write_bytes(image)
    dst = tmp_path / "disk.raw"
    return convert_to_raw(str(src), str(dst)), dst


@pytest.mark.parametrize("clusters", [
    {},
    {0: ("data", PATTERN)},
    {0: ("data", PATTERN), 3: ("data", PATTERN[::-1])},
    {4: ("data", PATTERN)},  # the partial last cluster
    {1: ("deflate", PATTERN), 2: ("zero", b"")},
    {0: ("data", PATTERN), 1: ("deflate", PATTERN[::-1]), 4: ("deflate", PATTERN)},
])
def test_decodes_clusters(tmp_path, clusters):
    size, dst = convert(tmp_path, build_qcow2(SIZE, clusters))
    assert size == SIZE
    assert dst.read_bytes() == expected_raw(SIZE, clusters)


def test_second_l2_table(tmp_path):
    # 512-byte clusters: one L2 table covers 64 of them, so cluster 70
    # is reached through the second L1 entry
    pattern = bytes(range(256)) * 2
    clusters = {3: ("data", pattern), 70: ("data", pattern[::-1])}
    image = build_qcow2(128 * 512, clusters, cluster_bits=9)
    size, dst = convert(tmp_path, image)
    assert size == 128 * 512
    assert dst.read_bytes() == expected_raw(128 * 512, clusters, cluster_bits=9)


def test_output_is_sparse(tmp_path):
    size = 64 * CS
    _, dst = convert(tmp_path, build_qcow2(size, {5: ("data", PATTERN)}))
    assert dst.stat().st_size == size
    assert dst.stat().st_blocks * 512 < size // 2


def test_rejects_truncated_image(tmp_path):
    image = build_qcow2(SIZE, {0: ("data", PATTERN)})
    with pytest.raises(Qcow2Error, match="outside the file"):
        convert(tmp_path, image[:-1])  # cuts the last-written L2 table


def test_rejects_corrupt_compressed_cluster(tmp_path):
    image = build_qcow2(SIZE, {1: ("compressed", b"\xff" * 100)})
    with pytest.raises(Qcow2Error, match="decompress"):
        convert(tmp_path, image)


def test_zero_flag_wins_over_preallocated_data(tmp_path):
    clusters = {1: ("zero", b""), 2: ("data", PATTERN)}
    _, dst = convert(tmp_path, build_qcow2(SIZE, clusters))
    assert dst.read_bytes() == expected_raw(SIZE, clusters)


@pytest.mark.parametrize("kind", ["outside", "misaligned"])
def test_rejects_bad_data_cluster_offset(tmp_path, kind):
    with pytest.raises(Qcow2Error, match="data cluster lies outside"):
        convert(tmp_path, build_qcow2(SIZE, {1: (kind, b"")}))


def test_decodes_zstd_clusters(tmp_path):
    clusters = {0: ("zstd", PATTERN), 2: ("data", PATTERN[::-1]),
                3: ("zstd", PATTERN[::-1])}
    size, dst = convert(tmp_path, build_qcow2(SIZE, clusters))
    assert size == SIZE
    assert dst.read_bytes() == expected_raw(SIZE, clusters)


def test_zstd_needs_the_module(tmp_path, monkeypatch):
    image = build_qcow2(SIZE, {1: ("zstd", PATTERN)})

    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr("importlib.import_module", missing)
    with pytest.raises(Qcow2Error, match="zstandard"):
        convert(tmp_path, image)


def deflate_compress(data):
    """Compress data as raw deflate, the way qcow2 stores it."""
    comp = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    return comp.compress(data) + comp.flush()


# Compressible, but not so much that cutting the stream leaves nothing to decode
NOISY = bytes(random.Random(1).choices(b"abcdefgh", k=CS))


@pytest.mark.parametrize("kind", ["deflate", "zstd"])
def test_rejects_short_compressed_cluster(tmp_path, kind):
    # A valid stream that expands to less than a full cluster
    image = build_qcow2(SIZE, {1: (kind, PATTERN[:CS // 2])})
    with pytest.raises(Qcow2Error, match="truncated or corrupt"):
        convert(tmp_path, image)


def test_rejects_truncated_deflate_cluster(tmp_path):
    payload = deflate_compress(NOISY)
    image = build_qcow2(SIZE, {1: ("compressed", payload[:len(payload) // 2])})
    with pytest.raises(Qcow2Error, match="truncated or corrupt"):
        convert(tmp_path, image)


def test_rejects_truncated_zstd_cluster(tmp_path):
    payload = zstd_compress(NOISY)
    # Cluster 0 only makes build_qcow2 mark the image as zstd
    clusters = {0: ("zstd", PATTERN),
                1: ("compressed", payload[:len(payload) // 2])}
    with pytest.raises(Qcow2Error, match="truncated or corrupt"):
        convert(tmp_path, build_qcow2(SIZE, clusters))


def test_rejects_oversized_deflate_cluster(tmp_path):
    # A valid stream that expands to two clusters
    payload = deflate_compress(PATTERN * 2)
    image = build_qcow2(SIZE, {1: ("compressed", payload)})
    with pytest.raises(Qcow2Error, match="truncated or corrupt"):
        convert(tmp_path, image)


def test_rejects_oversized_zstd_cluster(tmp_path):
    payload = zstd_compress(PATTERN * 2)
    clusters = {0: ("zstd", PATTERN), 1: ("compressed", payload)}
    with pytest.raises(Qcow2Error, match="truncated or corrupt"):
        convert(tmp_path, build_qcow2(SIZE, clusters))


def test_rejects_same_source_and_destination(tmp_path):
    image = build_qcow2(SIZE, {0: ("data", PATTERN)})
    path = tmp_path / "disk.qcow2"
    path.write_bytes(image)
    with pytest.raises(Qcow2Error, match="same file"):
        convert_to_raw(str(path), str(path))
    assert path.read_bytes() == image  # the source must survive untouched


def test_failed_conversion_leaves_no_output(tmp_path):
    clusters = {0: ("data", PATTERN), 1: ("compressed", b"\xff" * 100)}
    src = tmp_path / "disk.qcow2"
    src.write_bytes(build_qcow2(SIZE, clusters))
    dst = tmp_path / "disk.raw"
    with pytest.raises(Qcow2Error):
        convert_to_raw(str(src), str(dst))
    assert not dst.exists()


def test_ignores_l1_entries_past_the_end_of_the_disk(tmp_path):
    clusters = {0: ("data", PATTERN)}
    image = bytearray(build_qcow2(SIZE, clusters))
    struct.pack_into(">I", image, 36, 2)  # l1_size: one entry more than needed
    struct.pack_into(">Q", image, CS + 8, (1 << 63) | (1 << 40))  # bogus L2 offset
    size, dst = convert(tmp_path, bytes(image))
    assert size == SIZE
    assert dst.read_bytes() == expected_raw(SIZE, clusters)


def test_failure_keeps_existing_destination(tmp_path):
    clusters = {0: ("data", PATTERN), 1: ("compressed", b"\xff" * 100)}
    src = tmp_path / "disk.qcow2"
    src.write_bytes(build_qcow2(SIZE, clusters))
    dst = tmp_path / "disk.raw"
    dst.write_bytes(b"precious")
    with pytest.raises(Qcow2Error):
        convert_to_raw(str(src), str(dst))
    assert dst.read_bytes() == b"precious"
    # No temporary file is left behind either
    assert sorted(p.name for p in tmp_path.iterdir()) == ["disk.qcow2", "disk.raw"]


def test_success_replaces_existing_destination(tmp_path):
    clusters = {0: ("data", PATTERN)}
    (tmp_path / "disk.raw").write_bytes(b"old contents that are longer than nothing")
    size, dst = convert(tmp_path, build_qcow2(SIZE, clusters))
    assert size == SIZE
    assert dst.read_bytes() == expected_raw(SIZE, clusters)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["disk.qcow2", "disk.raw"]

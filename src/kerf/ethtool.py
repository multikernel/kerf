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

"""The receive-queue side of ethtool that kerf uses, as ioctls on the device.

Enough to give one IPv4 address a receive queue of its own: count the
queues, see which ones RSS spreads over, and keep the filters that steer
by destination address.
"""
import array
import fcntl
import socket
import struct
from typing import Callable, List, NamedTuple, Optional, Set

SIOCETHTOOL = 0x8946
ETHTOOL_GRXRINGS = 0x2D
ETHTOOL_GRXCLSRLCNT, ETHTOOL_GRXCLSRULE, ETHTOOL_GRXCLSRLALL = 0x2E, 0x2F, 0x30
ETHTOOL_SRXCLSRLDEL, ETHTOOL_SRXCLSRLINS = 0x31, 0x32
ETHTOOL_GRXFHINDIR = 0x38

TCP_V4_FLOW, UDP_V4_FLOW, IPV4_USER_FLOW = 1, 2, 13
# Drivers differ on whether a plain IPv4 filter also takes TCP and UDP
FLOWS = (TCP_V4_FLOW, UDP_V4_FLOW, IPV4_USER_FLOW)
ETH_RX_NFC_IP4 = 1
RX_CLS_LOC_SPECIAL = 0x80000000
RX_CLS_LOC_ANY = 0xFFFFFFFF

# struct ethtool_rxnfc: cmd, flow_type, data, then the flow spec, then rule_cnt
RXNFC_SIZE = 192
RXNFC_HEAD = struct.Struct("=IIQ")
FS_FLOW_TYPE, FS_MATCH, FS_MASK, FS_RING, FS_LOCATION = 16, 20, 92, 168, 176
RULE_CNT, RULE_LOCS = 184, 188
# Source and destination address open every IPv4 match; only the second is set
DST = struct.Struct("=4x4s")


class Rule(NamedTuple):
    location: int
    queue: int
    dst: Optional[str]     # the one destination address it matches, if that is all it matches on


def _ioctl(nic: str, request: bytes) -> bytes:
    buf = array.array("B", request)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        fcntl.ioctl(sock, SIOCETHTOOL, struct.pack("16sP", nic.encode(), buf.buffer_info()[0]))
    return buf.tobytes()


class Ethtool:
    def __init__(self, ioctl: Callable[[str, bytes], bytes] = _ioctl):
        self.ioctl = ioctl

    def _rxnfc(self, nic: str, cmd: int, data: int = 0, spec: bytes = b"", locs: int = 0) -> bytes:
        request = bytearray(RXNFC_SIZE - 4 + 4 * max(locs, 1))
        RXNFC_HEAD.pack_into(request, 0, cmd, 0, data)
        request[FS_FLOW_TYPE:FS_FLOW_TYPE + len(spec)] = spec
        struct.pack_into("=I", request, RULE_CNT, locs)
        return self.ioctl(nic, bytes(request))

    def rings(self, nic: str) -> int:
        """How many receive queues the device has."""
        return RXNFC_HEAD.unpack_from(self._rxnfc(nic, ETHTOOL_GRXRINGS))[2]

    def rss_queues(self, nic: str) -> Set[int]:
        """The receive queues that unsteered traffic is spread over."""
        size = struct.unpack_from("=II", self.ioctl(nic, struct.pack("=II", ETHTOOL_GRXFHINDIR, 0)))[1]
        if not size:
            return set()
        table = self.ioctl(nic, struct.pack("=II", ETHTOOL_GRXFHINDIR, size) + bytes(4 * size))
        return set(struct.unpack_from(f"={size}I", table, 8))

    def _locations(self, nic: str) -> List[int]:
        count = struct.unpack_from("=I", self._rxnfc(nic, ETHTOOL_GRXCLSRLCNT), RULE_CNT)[0]
        if not count:
            return []
        reply = self._rxnfc(nic, ETHTOOL_GRXCLSRLALL, locs=count)
        count = struct.unpack_from("=I", reply, RULE_CNT)[0]
        return list(struct.unpack_from(f"={count}I", reply, RULE_LOCS))

    def rules(self, nic: str) -> List[Rule]:
        """Every receive filter on the device."""
        rules = []
        for location in self._locations(nic):
            spec = struct.pack(f"={FS_LOCATION - FS_FLOW_TYPE}xI", location)
            reply = self._rxnfc(nic, ETHTOOL_GRXCLSRULE, spec=spec)
            flow = struct.unpack_from("=I", reply, FS_FLOW_TYPE)[0]
            queue = struct.unpack_from("=Q", reply, FS_RING)[0]
            match, mask = reply[FS_MATCH:FS_MATCH + 8], reply[FS_MASK:FS_MASK + 8]
            by_dst = flow in FLOWS and mask == DST.pack(b"\xff" * 4)
            rules.append(Rule(location, queue, socket.inet_ntoa(match[4:8]) if by_dst else None))
        return rules

    def _free_location(self, nic: str) -> int:
        """Where a new filter goes: wherever the driver likes, or the first gap."""
        reply = self._rxnfc(nic, ETHTOOL_GRXCLSRLCNT)
        if RXNFC_HEAD.unpack_from(reply)[2] & RX_CLS_LOC_SPECIAL:
            return RX_CLS_LOC_ANY
        used = set(self._locations(nic))
        count = struct.unpack_from("=I", reply, RULE_CNT)[0]
        size = RXNFC_HEAD.unpack_from(self._rxnfc(nic, ETHTOOL_GRXCLSRLALL, locs=count))[2]
        for location in range(size):
            if location not in used:
                return location
        raise OSError(0, f"{nic}: no room for another receive filter")

    def steer(self, nic: str, flow: int, address: str, queue: int) -> None:
        """Send packets of the flow type for the address to the queue."""
        spec = bytearray(FS_LOCATION + 4 - FS_FLOW_TYPE)
        struct.pack_into("=I", spec, 0, flow)
        DST.pack_into(spec, FS_MATCH - FS_FLOW_TYPE, socket.inet_aton(address))
        DST.pack_into(spec, FS_MASK - FS_FLOW_TYPE, b"\xff" * 4)
        if flow == IPV4_USER_FLOW:
            spec[FS_MATCH - FS_FLOW_TYPE + 13] = ETH_RX_NFC_IP4
        struct.pack_into("=QI", spec, FS_RING - FS_FLOW_TYPE, queue, self._free_location(nic))
        self._rxnfc(nic, ETHTOOL_SRXCLSRLINS, spec=bytes(spec))

    def unsteer(self, nic: str, location: int) -> None:
        spec = struct.pack(f"={FS_LOCATION - FS_FLOW_TYPE}xI", location)
        self._rxnfc(nic, ETHTOOL_SRXCLSRLDEL, spec=spec)

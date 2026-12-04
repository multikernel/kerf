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

"""The few rtnetlink requests kerf makes, spoken to the kernel directly.

IPv4 only, which is all an instance's address can be: bring a link up, look
a route up, keep host routes on a device, and keep proxy ARP entries.
"""
import os
import socket
import struct
from typing import Iterator, List, NamedTuple, Optional, Tuple

NLMSG_ERROR, NLMSG_DONE = 2, 3
NLM_F_REQUEST, NLM_F_ACK = 0x1, 0x4
NLM_F_DUMP = 0x300
NLM_F_REPLACE, NLM_F_CREATE = 0x100, 0x400

RTM_NEWLINK = 16
RTM_NEWROUTE, RTM_DELROUTE, RTM_GETROUTE = 24, 25, 26
RTM_NEWNEIGH, RTM_DELNEIGH, RTM_GETNEIGH = 28, 29, 30

RTA_DST, RTA_OIF, RTA_GATEWAY = 1, 4, 5
NDA_DST = 1

RT_TABLE_MAIN = 254
RTPROT_STATIC = 4
RT_SCOPE_LINK, RT_SCOPE_NOWHERE = 253, 255
RTN_UNICAST, RTN_LOCAL = 1, 2
NUD_PERMANENT = 0x80
NTF_PROXY = 0x08
IFF_UP = 0x1

NLMSGHDR = struct.Struct("=IHHII")
IFINFOMSG = struct.Struct("=BxHiII")     # family, type, index, flags, change
RTMSG = struct.Struct("=BBBBBBBBI")      # family, dst_len, src_len, tos, table, protocol, scope, type, flags
NDMSG = struct.Struct("=BxxxiHBB")       # family, ifindex, state, flags, type
RTATTR = struct.Struct("=HH")


class Route(NamedTuple):
    dev: Optional[int]     # ifindex of the device it leaves through
    gateway: bool          # whether a router stands between
    local: bool            # whether the address is this host's own


def _align(n: int) -> int:
    return (n + 3) & ~3


def _attr(kind: int, data: bytes) -> bytes:
    return RTATTR.pack(RTATTR.size + len(data), kind) + data + b"\0" * (_align(len(data)) - len(data))


def _attrs(data: bytes) -> dict:
    found = {}
    while len(data) >= RTATTR.size:
        length, kind = RTATTR.unpack_from(data)
        if length < RTATTR.size:
            break
        found[kind] = data[RTATTR.size:length]
        data = data[_align(length):]
    return found


class Rtnl:
    def __init__(self, sock=None):
        self.sock = sock or socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE)
        self.seq = 0

    def _replies(self, kind: int, flags: int, body: bytes, what: str) -> Iterator[Tuple[int, bytes]]:
        """Send one request and yield what the kernel answers it with."""
        self.seq += 1
        flags |= NLM_F_REQUEST
        self.sock.send(NLMSGHDR.pack(NLMSGHDR.size + len(body), kind, flags, self.seq, 0) + body)
        while True:
            data = self.sock.recv(65536)
            while len(data) >= NLMSGHDR.size:
                length, reply, _, seq, _ = NLMSGHDR.unpack_from(data)
                payload = data[NLMSGHDR.size:length]
                data = data[_align(length):]
                if seq != self.seq:
                    continue
                if reply == NLMSG_DONE:
                    return
                if reply == NLMSG_ERROR:
                    error = -struct.unpack_from("=i", payload)[0]
                    if error:
                        raise OSError(error, f"{what}: {os.strerror(error)}")
                    return
                yield reply, payload
                # Only an acknowledged or dumped request has more to come
                if not flags & (NLM_F_ACK | NLM_F_DUMP):
                    return

    def _do(self, kind: int, flags: int, body: bytes, what: str) -> None:
        for _ in self._replies(kind, flags | NLM_F_ACK, body, what):
            pass

    def link_up(self, ifindex: int) -> None:
        self._do(RTM_NEWLINK, 0, IFINFOMSG.pack(socket.AF_UNSPEC, 0, ifindex, IFF_UP, IFF_UP),
                 "link up")

    def route_get(self, address: str) -> Route:
        """The route the host would take to the address."""
        body = RTMSG.pack(socket.AF_INET, 32, 0, 0, 0, 0, 0, 0, 0) + \
            _attr(RTA_DST, socket.inet_aton(address))
        for _, payload in self._replies(RTM_GETROUTE, 0, body, f"route to {address}"):
            kind = RTMSG.unpack_from(payload)[7]
            attrs = _attrs(payload[RTMSG.size:])
            dev = struct.unpack("=i", attrs[RTA_OIF])[0] if RTA_OIF in attrs else None
            return Route(dev, RTA_GATEWAY in attrs, kind == RTN_LOCAL)
        raise OSError(0, f"route to {address}: no answer")

    @staticmethod
    def _host_route(address: str, ifindex: int, scope: int, kind: int, protocol: int) -> bytes:
        return RTMSG.pack(socket.AF_INET, 32, 0, 0, RT_TABLE_MAIN, protocol, scope, kind, 0) + \
            _attr(RTA_DST, socket.inet_aton(address)) + _attr(RTA_OIF, struct.pack("=i", ifindex))

    def route_replace(self, address: str, ifindex: int) -> None:
        """Route the one address to the device."""
        self._do(RTM_NEWROUTE, NLM_F_CREATE | NLM_F_REPLACE,
                 self._host_route(address, ifindex, RT_SCOPE_LINK, RTN_UNICAST, RTPROT_STATIC),
                 f"route {address}")

    def route_del(self, address: str, ifindex: int) -> None:
        self._do(RTM_DELROUTE, 0, self._host_route(address, ifindex, RT_SCOPE_NOWHERE, 0, 0),
                 f"unroute {address}")

    def host_routes(self, ifindex: int) -> List[str]:
        """The single addresses routed to the device."""
        addresses = []
        body = RTMSG.pack(socket.AF_INET, 0, 0, 0, 0, 0, 0, 0, 0)
        for _, payload in self._replies(RTM_GETROUTE, NLM_F_DUMP, body, "list routes"):
            _, dst_len, _, _, table, _, _, kind, _ = RTMSG.unpack_from(payload)
            attrs = _attrs(payload[RTMSG.size:])
            if (dst_len == 32 and table == RT_TABLE_MAIN and kind == RTN_UNICAST and
                    attrs.get(RTA_OIF) == struct.pack("=i", ifindex) and RTA_DST in attrs):
                addresses.append(socket.inet_ntoa(attrs[RTA_DST]))
        return addresses

    @staticmethod
    def _proxy(address: str, ifindex: int) -> bytes:
        return NDMSG.pack(socket.AF_INET, ifindex, NUD_PERMANENT, NTF_PROXY, 0) + \
            _attr(NDA_DST, socket.inet_aton(address))

    def proxy_replace(self, address: str, ifindex: int) -> None:
        """Answer ARP for the address on the device."""
        self._do(RTM_NEWNEIGH, NLM_F_CREATE | NLM_F_REPLACE, self._proxy(address, ifindex),
                 f"proxy {address}")

    def proxy_del(self, address: str, ifindex: int) -> None:
        self._do(RTM_DELNEIGH, 0, self._proxy(address, ifindex), f"unproxy {address}")

    def proxies(self) -> List[Tuple[str, int]]:
        """Every proxy ARP entry, as (address, ifindex)."""
        entries = []
        body = NDMSG.pack(socket.AF_INET, 0, 0, NTF_PROXY, 0)
        for _, payload in self._replies(RTM_GETNEIGH, NLM_F_DUMP, body, "list proxies"):
            ifindex = NDMSG.unpack_from(payload)[1]
            attrs = _attrs(payload[NDMSG.size:])
            if NDA_DST in attrs and len(attrs[NDA_DST]) == 4:
                entries.append((socket.inet_ntoa(attrs[NDA_DST]), ifindex))
        return entries

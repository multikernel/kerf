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

"""Reach an instance's virtio-net device through the host's own forwarding.

The kernel gives every virtio-net device of an instance a host netdev,
"mk-<instance>-<index>", peered with the interface inside the instance.
Routing the instance's address to that netdev and answering ARP for it on
the host interface whose network the address belongs to puts the instance
on that network behind the host's MAC. Nothing is attached to the host
interface, which stays an ordinary one that the host keeps using.

Nothing is remembered here: the routes on the instance's netdev say which
addresses were routed, and the proxy entries are found from those.
"""
import re
import socket
from pathlib import Path
from typing import List, NamedTuple, Optional

from .ethtool import FLOWS, Ethtool
from .rtnl import Rtnl

SYSFS_NET = Path("/sys/class/net")
PROC_NET = Path("/proc/sys/net")


class VnetError(Exception):
    pass


class Routed(NamedTuple):
    dev: str               # the instance's netdev on the host
    nic: Optional[str]     # the host interface that answers ARP for it, if any
    forwarding: bool       # whether that interface forwards, as it must
    queue: Optional[int]   # the receive queue of that interface the address has to itself


class Vnet:
    def __init__(self, rtnl=None, ethtool=None, sysfs_net: Path = SYSFS_NET, proc_net: Path = PROC_NET,
                 ifindex=socket.if_nametoindex, ifname=socket.if_indextoname):
        self._rtnl = rtnl
        self.ethtool = ethtool or Ethtool()
        self.sysfs_net = Path(sysfs_net)
        self.proc_net = Path(proc_net)
        self.ifindex = ifindex
        self.ifname = ifname

    @property
    def rtnl(self):
        if self._rtnl is None:
            self._rtnl = Rtnl()
        return self._rtnl

    def netdevs(self, instance: str) -> List[str]:
        """The instance's netdevs, named "mk-<first 9 chars>-<index>" by the kernel."""
        name = re.compile(rf"mk-{re.escape(instance[:9])}-\d+")
        return sorted(p.name for p in self.sysfs_net.glob("mk-*") if name.fullmatch(p.name))

    @staticmethod
    def netdev(instance: str, index: int) -> str:
        """The netdev of the instance's virtio device with that index."""
        return f"mk-{instance[:9]}-{index}"

    def _set(self, key: str, value: str) -> None:
        (self.proc_net / key).write_text(value + "\n")

    def _on_link_nic(self, address: str) -> Optional[str]:
        """The host interface whose network the address is on, where its
        neighbours will ask for it."""
        route = self.rtnl.route_get(address)
        if route.local:
            raise VnetError(f"{address} is an address of the host")
        if route.gateway or route.dev is None:
            return None
        return self.ifname(route.dev)

    def _steer(self, nic: str, address: str) -> Optional[int]:
        """Give the address a receive queue that the host has left out of RSS
        and that no filter uses yet; None when there is none to take."""
        try:
            taken = {rule.queue for rule in self.ethtool.rules(nic)}
            free = set(range(self.ethtool.rings(nic))) - self.ethtool.rss_queues(nic) - taken
        except OSError:
            return None
        if not free:
            return None
        queue, steered = min(free), False
        for flow in FLOWS:
            try:
                self.ethtool.steer(nic, flow, address, queue)
                steered = True
            except OSError:
                pass
        return queue if steered else None

    def _unsteer(self, nic: str, address: str) -> None:
        try:
            for rule in self.ethtool.rules(nic):
                if rule.dst == address:
                    self.ethtool.unsteer(nic, rule.location)
        except OSError:
            pass

    def route(self, dev: str, address: str) -> Routed:
        """Route the address to the netdev, and answer for it where it is on link."""
        nic = self._on_link_nic(address)

        self.rtnl.link_up(self.ifindex(dev))
        # The instance asks for its neighbours on this link, where only the host can answer
        self._set(f"ipv4/conf/{dev}/forwarding", "1")
        self._set(f"ipv4/conf/{dev}/proxy_arp", "1")
        self._set(f"ipv4/neigh/{dev}/proxy_delay", "0")
        self.rtnl.route_replace(address, self.ifindex(dev))
        if not nic:
            return Routed(dev, None, True, None)
        self.rtnl.proxy_replace(address, self.ifindex(nic))
        forwarding = (self.proc_net / f"ipv4/conf/{nic}/forwarding").read_text().strip() == "1"
        return Routed(dev, nic, forwarding, self._steer(nic, address))

    def unroute(self, instance: str) -> List[str]:
        """Undo route() for every netdev of the instance; returns the addresses."""
        addresses = []
        for dev in self.netdevs(instance):
            for address in self.rtnl.host_routes(self.ifindex(dev)):
                for proxied, nic in self.rtnl.proxies():
                    if proxied == address:
                        self._unsteer(self.ifname(nic), address)
                        self.rtnl.proxy_del(address, nic)
                self.rtnl.route_del(address, self.ifindex(dev))
                addresses.append(address)
        return addresses

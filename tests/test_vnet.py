import pytest

from kerf.ethtool import FLOWS, Rule
from kerf.rtnl import Route
from kerf.vnet import Routed, Vnet, VnetError

IFINDEX = {"mk-web-0": 5, "mk-web-1-0": 6, "enp1s0": 2}
IFNAME = {index: name for name, index in IFINDEX.items()}


class FakeRtnl:
    """Stands in for the kernel: keeps routes and proxy entries, logs changes."""

    def __init__(self, get):
        self.get = get          # address -> the route the host would take
        self.routes = {}        # ifindex -> [address]
        self.proxied = []       # (address, ifindex)
        self.log = []

    def route_get(self, address):
        return self.get[address]

    def host_routes(self, ifindex):
        return list(self.routes.get(ifindex, []))

    def proxies(self):
        return list(self.proxied)

    def link_up(self, ifindex):
        self.log.append(("up", ifindex))

    def route_replace(self, address, ifindex):
        self.log.append(("route", address, ifindex))
        self.routes.setdefault(ifindex, []).append(address)

    def route_del(self, address, ifindex):
        self.log.append(("unroute", address, ifindex))
        self.routes[ifindex].remove(address)

    def proxy_replace(self, address, ifindex):
        self.log.append(("proxy", address, ifindex))
        self.proxied.append((address, ifindex))

    def proxy_del(self, address, ifindex):
        self.log.append(("unproxy", address, ifindex))
        self.proxied.remove((address, ifindex))


ON_LINK = Route(dev=2, gateway=False, local=False)
BEHIND_GATEWAY = Route(dev=2, gateway=True, local=False)
LOCAL = Route(dev=1, gateway=False, local=True)


class FakeEthtool:
    """A device with some receive queues, a few of them left out of RSS."""

    def __init__(self, rings=0, rss=(), rules=(), refuse=()):
        self.ring_count, self.rss, self.filters, self.refuse = rings, set(rss), list(rules), refuse

    def rings(self, _nic):
        if not self.ring_count:
            raise OSError(95, "Operation not supported")
        return self.ring_count

    def rss_queues(self, _nic):
        return set(self.rss)

    def rules(self, _nic):
        return list(self.filters)

    def steer(self, _nic, flow, address, queue):
        if flow in self.refuse:
            raise OSError(95, "Operation not supported")
        self.filters.append(Rule(len(self.filters), queue, address))

    def unsteer(self, _nic, location):
        self.filters = [rule for rule in self.filters if rule.location != location]


def _env(tmp_path, get, devs=("mk-web-0", "mk-web-1-0", "enp1s0"), forwarding="1", ethtool=None):
    for dev in devs:
        (tmp_path / "net" / dev).mkdir(parents=True)
        (tmp_path / "proc/ipv4/conf" / dev).mkdir(parents=True)
        (tmp_path / "proc/ipv4/neigh" / dev).mkdir(parents=True)
    (tmp_path / "proc/ipv4/conf/enp1s0/forwarding").write_text(forwarding + "\n")
    rtnl = FakeRtnl(get)
    vnet = Vnet(rtnl=rtnl, ethtool=ethtool or FakeEthtool(), sysfs_net=tmp_path / "net", proc_net=tmp_path / "proc",
                ifindex=IFINDEX.__getitem__, ifname=IFNAME.__getitem__)
    return rtnl, vnet


def test_netdevs_are_the_instances_own(tmp_path):
    _, vnet = _env(tmp_path, {})
    assert vnet.netdevs("web") == ["mk-web-0"]
    assert vnet.netdevs("web-1") == ["mk-web-1-0"]
    assert vnet.netdevs("db") == []


def test_route_puts_the_instance_on_the_hosts_network(tmp_path):
    rtnl, vnet = _env(tmp_path, {"192.168.1.50": ON_LINK})
    assert vnet.route("mk-web-0", "192.168.1.50") == Routed("mk-web-0", "enp1s0", True, None)
    assert rtnl.routes == {5: ["192.168.1.50"]}
    assert rtnl.proxied == [("192.168.1.50", 2)]
    conf = tmp_path / "proc/ipv4/conf/mk-web-0"
    assert (conf / "forwarding").read_text() == "1\n"
    assert (conf / "proxy_arp").read_text() == "1\n"
    assert (tmp_path / "proc/ipv4/neigh/mk-web-0/proxy_delay").read_text() == "0\n"
    # the host interface's own settings are the host's to make
    assert (tmp_path / "proc/ipv4/conf/enp1s0/forwarding").read_text() == "1\n"
    assert not (tmp_path / "proc/ipv4/conf/enp1s0/proxy_arp").exists()


def test_route_reports_a_host_interface_that_does_not_forward(tmp_path):
    _, vnet = _env(tmp_path, {"192.168.1.50": ON_LINK}, forwarding="0")
    assert vnet.route("mk-web-0", "192.168.1.50").forwarding is False
    assert (tmp_path / "proc/ipv4/conf/enp1s0/forwarding").read_text() == "0\n"


def test_an_address_on_no_host_network_is_only_routed(tmp_path):
    rtnl, vnet = _env(tmp_path, {"10.9.0.2": BEHIND_GATEWAY})
    assert vnet.route("mk-web-0", "10.9.0.2") == Routed("mk-web-0", None, True, None)
    assert rtnl.routes == {5: ["10.9.0.2"]}
    assert not rtnl.proxied


def test_the_hosts_own_address_is_refused(tmp_path):
    rtnl, vnet = _env(tmp_path, {"192.168.1.5": LOCAL})
    with pytest.raises(VnetError, match="address of the host"):
        vnet.route("mk-web-0", "192.168.1.5")
    assert not rtnl.log


def test_unroute_undoes_route_and_nothing_else(tmp_path):
    rtnl, vnet = _env(tmp_path, {"192.168.1.50": ON_LINK, "192.168.1.51": ON_LINK})
    vnet.route("mk-web-0", "192.168.1.50")
    vnet.route("mk-web-1-0", "192.168.1.51")
    assert vnet.unroute("web") == ["192.168.1.50"]
    assert rtnl.routes == {5: [], 6: ["192.168.1.51"]}
    assert rtnl.proxied == [("192.168.1.51", 2)]
    assert not vnet.unroute("web")


def test_netdev_is_named_after_the_device_index():
    assert Vnet.netdev("web-server-1", 2) == "mk-web-serve-2"


def test_an_address_takes_a_queue_left_out_of_rss(tmp_path):
    ethtool = FakeEthtool(rings=8, rss=range(6), rules=[Rule(0, 6, "192.168.1.9")])
    _, vnet = _env(tmp_path, {"192.168.1.50": ON_LINK, "192.168.1.51": ON_LINK}, ethtool=ethtool)
    assert vnet.route("mk-web-0", "192.168.1.50").queue == 7
    assert [r.queue for r in ethtool.filters if r.dst == "192.168.1.50"] == [7] * len(FLOWS)
    # every queue outside RSS is now spoken for
    assert vnet.route("mk-web-1-0", "192.168.1.51").queue is None
    vnet.unroute("web")
    assert ethtool.filters == [Rule(0, 6, "192.168.1.9")]


def test_no_queue_is_taken_from_rss_or_from_a_device_without_filters(tmp_path):
    for ethtool in (FakeEthtool(rings=8, rss=range(8)), FakeEthtool()):
        _, vnet = _env(tmp_path / str(ethtool.ring_count), {"192.168.1.50": ON_LINK}, ethtool=ethtool)
        assert vnet.route("mk-web-0", "192.168.1.50").queue is None
        assert ethtool.filters == []


def test_one_accepted_flow_type_is_enough(tmp_path):
    ethtool = FakeEthtool(rings=2, rss=[0], refuse=FLOWS[:2])
    _, vnet = _env(tmp_path, {"192.168.1.50": ON_LINK}, ethtool=ethtool)
    assert vnet.route("mk-web-0", "192.168.1.50").queue == 1
    assert len(ethtool.filters) == 1

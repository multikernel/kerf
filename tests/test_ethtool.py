import socket
import struct

import pytest

from kerf.ethtool import (ETHTOOL_GRXCLSRLALL, ETHTOOL_GRXCLSRLCNT, ETHTOOL_GRXCLSRULE,
                          ETHTOOL_GRXFHINDIR, ETHTOOL_GRXRINGS, ETHTOOL_SRXCLSRLDEL,
                          ETHTOOL_SRXCLSRLINS, IPV4_USER_FLOW, RX_CLS_LOC_ANY, RX_CLS_LOC_SPECIAL,
                          TCP_V4_FLOW, Ethtool, Rule)

# Offsets in struct ethtool_rxnfc, as <linux/ethtool.h> lays it out on 64 bit
DATA, FLOW, MATCH, MASK, RING, LOCATION, RULE_CNT, RULE_LOCS, SIZE = 8, 16, 20, 92, 168, 176, 184, 188, 192


def _stored(flow, dst, queue, mask=b"\xff" * 4, sport_mask=b""):
    spec = bytearray(SIZE)
    struct.pack_into("=I", spec, FLOW, flow)
    spec[MATCH + 4:MATCH + 8] = socket.inet_aton(dst)
    spec[MASK + 4:MASK + 8] = mask
    spec[MASK:MASK + len(sport_mask)] = sport_mask
    struct.pack_into("=Q", spec, RING, queue)
    return spec


class FakeNic:
    """Answers the ethtool requests the way a driver would."""

    def __init__(self, rings=8, indir=(), rules=None, special=True, table=16):
        self.rings, self.indir, self.rules = rings, list(indir), dict(rules or {})
        self.special, self.table = special, table
        self.inserted = []

    def __call__(self, nic, request):
        reply = bytearray(request)
        cmd = struct.unpack_from("=I", request)[0]
        if cmd == ETHTOOL_GRXFHINDIR:
            size = struct.unpack_from("=I", request, 4)[0]
            struct.pack_into("=I", reply, 4, len(self.indir))
            if size:
                struct.pack_into(f"={size}I", reply, 8, *self.indir)
        elif cmd == ETHTOOL_GRXRINGS:
            struct.pack_into("=Q", reply, DATA, self.rings)
        elif cmd == ETHTOOL_GRXCLSRLCNT:
            struct.pack_into("=Q", reply, DATA, RX_CLS_LOC_SPECIAL if self.special else 0)
            struct.pack_into("=I", reply, RULE_CNT, len(self.rules))
        elif cmd == ETHTOOL_GRXCLSRLALL:
            struct.pack_into("=Q", reply, DATA, self.table)
            struct.pack_into(f"={len(self.rules)}I", reply, RULE_LOCS, *sorted(self.rules))
        elif cmd == ETHTOOL_GRXCLSRULE:
            location = struct.unpack_from("=I", request, LOCATION)[0]
            reply[FLOW:RULE_CNT] = self.rules[location][FLOW:RULE_CNT]
        elif cmd == ETHTOOL_SRXCLSRLINS:
            assert len(request) == SIZE
            self.inserted.append(bytes(request))
        elif cmd == ETHTOOL_SRXCLSRLDEL:
            del self.rules[struct.unpack_from("=I", request, LOCATION)[0]]
        return bytes(reply)


def test_rings_and_the_queues_rss_spreads_over():
    ethtool = Ethtool(FakeNic(rings=8, indir=[0, 1, 2, 3, 4, 5] * 4))
    assert ethtool.rings("eth0") == 8
    assert ethtool.rss_queues("eth0") == {0, 1, 2, 3, 4, 5}


def test_rules_tell_a_filter_on_destination_address_from_any_other():
    nic = FakeNic(rules={3: _stored(TCP_V4_FLOW, "192.168.1.50", 7),
                         5: _stored(TCP_V4_FLOW, "192.168.1.60", 6, sport_mask=b"\xff" * 4),
                         9: _stored(TCP_V4_FLOW, "192.168.1.0", 6, mask=b"\xff\xff\xff\x00")})
    assert Ethtool(nic).rules("eth0") == [Rule(3, 7, "192.168.1.50"), Rule(5, 6, None), Rule(9, 6, None)]


def test_no_rules_no_requests_for_them():
    assert not Ethtool(FakeNic()).rules("eth0")


@pytest.mark.parametrize("special,location", [(True, RX_CLS_LOC_ANY), (False, 1)])
def test_steer_matches_only_the_destination_address(special, location):
    nic = FakeNic(special=special, rules={0: _stored(TCP_V4_FLOW, "192.168.1.9", 6)})
    Ethtool(nic).steer("eth0", IPV4_USER_FLOW, "192.168.1.50", 7)
    assert len(nic.inserted) == 1
    rule = nic.inserted[0]
    assert struct.unpack_from("=I", rule, FLOW)[0] == IPV4_USER_FLOW
    assert rule[MATCH:MATCH + 8] == bytes(4) + socket.inet_aton("192.168.1.50")
    assert rule[MASK:MASK + 8] == bytes(4) + b"\xff" * 4
    assert rule[MATCH + 13] == 1 and rule[MASK + 8:RING] == bytes(RING - MASK - 8)
    assert struct.unpack_from("=QI", rule, RING) == (7, location)


def test_a_full_table_refuses_another_filter():
    nic = FakeNic(special=False, table=1, rules={0: _stored(TCP_V4_FLOW, "192.168.1.9", 6)})
    with pytest.raises(OSError, match="no room"):
        Ethtool(nic).steer("eth0", TCP_V4_FLOW, "192.168.1.50", 7)


def test_unsteer_removes_the_filter_at_the_location():
    nic = FakeNic(rules={3: _stored(TCP_V4_FLOW, "192.168.1.50", 7)})
    Ethtool(nic).unsteer("eth0", 3)
    assert not nic.rules

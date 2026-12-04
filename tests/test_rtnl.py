import errno
import socket
import struct

import pytest

from kerf.rtnl import (NDA_DST, NDMSG, NLM_F_ACK, NLM_F_DUMP, NLM_F_REQUEST, NLMSG_DONE,
                       NLMSG_ERROR, NLMSGHDR, NTF_PROXY, RTA_DST, RTA_GATEWAY, RTA_OIF, RTM_GETROUTE,
                       RTM_NEWNEIGH, RTM_NEWROUTE, RTMSG, RTN_LOCAL, RTN_UNICAST, RT_TABLE_MAIN,
                       Route, Rtnl, _attr, _attrs)


def _msg(kind, seq, payload):
    return NLMSGHDR.pack(NLMSGHDR.size + len(payload), kind, 0, seq, 0) + payload


def _ack(seq, error=0):
    return _msg(NLMSG_ERROR, seq, struct.pack("=i", -error) + b"\0" * NLMSGHDR.size)


def _route(seq, address, dst_len, oif, kind=RTN_UNICAST, table=RT_TABLE_MAIN, gateway=None):
    attrs = _attr(RTA_DST, socket.inet_aton(address)) + _attr(RTA_OIF, struct.pack("=i", oif))
    if gateway:
        attrs += _attr(RTA_GATEWAY, socket.inet_aton(gateway))
    return _msg(RTM_NEWROUTE, seq, RTMSG.pack(socket.AF_INET, dst_len, 0, 0, table, 0, 0, kind, 0) + attrs)


class FakeSock:
    """Answers each request with the datagrams queued for it."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.sent = []
        self.pending = []

    def send(self, data):
        self.sent.append(data)
        self.pending = list(self.answers.pop(0)(len(self.sent)))

    def recv(self, _size):
        return self.pending.pop(0)


def test_attributes_round_trip_with_padding():
    data = _attr(1, b"abcde") + _attr(2, b"wxyz")
    assert len(data) == 12 + 8
    assert _attrs(data) == {1: b"abcde", 2: b"wxyz"}


def test_route_get_tells_on_link_from_routed_from_local():
    sock = FakeSock(lambda seq: [_route(seq, "192.168.1.50", 32, 2)],
                    lambda seq: [_route(seq, "8.8.8.8", 32, 2, gateway="192.168.1.1")],
                    lambda seq: [_route(seq, "192.168.1.5", 32, 1, kind=RTN_LOCAL)])
    rtnl = Rtnl(sock)
    assert rtnl.route_get("192.168.1.50") == Route(2, False, False)
    assert rtnl.route_get("8.8.8.8") == Route(2, True, False)
    assert rtnl.route_get("192.168.1.5") == Route(1, False, True)
    _, kind, flags, seq, _ = NLMSGHDR.unpack_from(sock.sent[0])
    assert (kind, flags, seq) == (RTM_GETROUTE, NLM_F_REQUEST, 1)


def test_a_refused_request_raises_the_kernels_errno():
    rtnl = Rtnl(FakeSock(lambda seq: [_ack(seq, errno.EPERM)], lambda seq: [_ack(seq)]))
    with pytest.raises(OSError) as e:
        rtnl.route_replace("192.168.1.50", 5)
    assert e.value.errno == errno.EPERM
    rtnl.route_del("192.168.1.50", 5)


def test_a_change_asks_for_an_acknowledgement():
    sock = FakeSock(lambda seq: [_ack(seq)])
    Rtnl(sock).proxy_replace("192.168.1.50", 2)
    length, _, flags, _, _ = NLMSGHDR.unpack_from(sock.sent[0])
    assert flags & NLM_F_ACK and length == len(sock.sent[0])
    _, ifindex, _, ndm_flags, _ = NDMSG.unpack_from(sock.sent[0], NLMSGHDR.size)
    assert (ifindex, ndm_flags) == (2, NTF_PROXY)


def test_host_routes_are_the_single_addresses_on_the_device():
    def dump(seq):
        return [_route(seq, "192.168.1.50", 32, 5) + _route(seq, "10.9.0.0", 24, 5)
                + _route(seq, "192.168.1.60", 32, 6),
                _route(seq, "192.168.1.70", 32, 5, table=255) + _route(seq, "192.168.1.51", 32, 5),
                _msg(NLMSG_DONE, seq, struct.pack("=i", 0))]
    sock = FakeSock(dump)
    assert Rtnl(sock).host_routes(5) == ["192.168.1.50", "192.168.1.51"]
    assert NLMSGHDR.unpack_from(sock.sent[0])[2] == NLM_F_REQUEST | NLM_F_DUMP


def test_proxies_lists_address_and_device():
    def dump(seq):
        entry = NDMSG.pack(socket.AF_INET, 2, 0, NTF_PROXY, 0) + _attr(NDA_DST, socket.inet_aton("192.168.1.50"))
        return [_msg(RTM_NEWNEIGH, seq, entry), _msg(NLMSG_DONE, seq, struct.pack("=i", 0))]
    assert Rtnl(FakeSock(dump)).proxies() == [("192.168.1.50", 2)]


def test_answers_to_other_requests_are_skipped():
    sock = FakeSock(lambda seq: [_ack(seq + 7) + _ack(seq)])
    Rtnl(sock).link_up(5)

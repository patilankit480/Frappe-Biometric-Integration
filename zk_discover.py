#!/usr/bin/env python3
"""
ZKTeco UDP broadcast discovery.

Sends a single CMD_CONNECT probe to every broadcast address on the host and
listens for replies. ZK devices answer regardless of which IP subnet they sit
on, as long as they share a Layer-2 broadcast domain with the PC (same switch /
same physical LAN) — which is exactly the "same LAN, different IP range" case.

This is the ZKTeco-native discovery mechanism and needs no subnet configuration.
Falls back gracefully: if broadcast is blocked, the caller still has its TCP scan.

Packet format mirrors pyzk's UDP framing (zk/base.py): the bare command header,
no TCP top header.
"""

import socket
import time
from struct import pack, unpack

USHRT_MAX = 65535
CMD_CONNECT = 1000
CMD_ACK_OK = 2000
CMD_ACK_UNAUTH = 2005

# A reply carrying any of these response codes is a genuine ZK device.
_ZK_REPLY_CODES = {CMD_ACK_OK, CMD_ACK_UNAUTH}


def _checksum(p):
    """ZK packet checksum, copied from zkemsdk.c (same as pyzk)."""
    l = len(p)
    checksum = 0
    while l > 1:
        checksum += unpack('H', pack('BB', p[0], p[1]))[0]
        p = p[2:]
        if checksum > USHRT_MAX:
            checksum -= USHRT_MAX
        l -= 2
    if l:
        checksum = checksum + p[-1]
    while checksum > USHRT_MAX:
        checksum -= USHRT_MAX
    checksum = ~checksum
    while checksum < 0:
        checksum += USHRT_MAX
    return pack('H', checksum)


def _make_connect_packet(session_id=0, reply_id=USHRT_MAX - 1):
    """Builds a CMD_CONNECT packet identical to pyzk's UDP connect header."""
    command_string = b''
    buf = pack('<4H', CMD_CONNECT, 0, session_id, reply_id) + command_string
    buf = unpack('8B', buf)
    checksum = unpack('H', _checksum(buf))[0]
    reply_id += 1
    if reply_id >= USHRT_MAX:
        reply_id -= USHRT_MAX
    return pack('<4H', CMD_CONNECT, checksum, session_id, reply_id) + command_string


def _broadcast_targets():
    """Returns the set of broadcast addresses to probe (per-interface + global)."""
    targets = {'255.255.255.255'}
    try:
        import psutil
        for _iface, addrs in psutil.net_if_addrs().items():
            for a in addrs:
                if a.family == socket.AF_INET and a.broadcast and not a.address.startswith('127.'):
                    targets.add(a.broadcast)
    except ImportError:
        pass
    return targets


def broadcast_discover(port=4370, timeout=2.0):
    """
    Broadcasts a ZK connect probe and collects responders.

    Returns a list of device IP strings. Empty list if none reply (or broadcast
    is blocked on the network).
    """
    packet = _make_connect_packet()
    found = {}

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    except OSError:
        pass
    sock.settimeout(timeout)

    for target in _broadcast_targets():
        try:
            sock.sendto(packet, (target, port))
        except OSError:
            pass

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data, addr = sock.recvfrom(1024)
        except (socket.timeout, OSError):
            break
        ip = addr[0]
        if ip in found or len(data) < 8:
            continue
        resp = unpack('<4H', data[:8])[0]
        if resp in _ZK_REPLY_CODES:
            found[ip] = resp

    sock.close()
    return list(found.keys())


def zk_probe(ip, port=4370, timeout=1.0):
    """
    Unicast CMD_CONNECT probe to a single host. Returns True if a genuine ZK
    device replies.

    ZK devices are UDP-native: their TCP service is often disabled, so a plain
    TCP port check misses a fully-working device. This UDP probe finds devices
    regardless of whether TCP is enabled, and works host-by-host (so it covers
    routed subnets where broadcast replies can't make it back).
    """
    packet = _make_connect_packet()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(packet, (ip, port))
        data, _addr = sock.recvfrom(1024)
        if len(data) >= 8 and unpack('<4H', data[:8])[0] in _ZK_REPLY_CODES:
            return True
    except OSError:
        pass
    finally:
        sock.close()
    return False


if __name__ == "__main__":
    print("[*] Broadcasting ZK discovery probe...")
    devices = broadcast_discover()
    if devices:
        print(f"[+] Found {len(devices)} device(s):")
        for ip in devices:
            print(f"    - {ip}")
    else:
        print("[!] No devices responded to broadcast.")
        print("[!] Either none present, or broadcast is blocked / device on a routed-only subnet.")

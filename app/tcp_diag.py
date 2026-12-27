"""Byte counters of every TCP socket, read from the kernel over netlink (sock_diag).

This is what `ss -ti` prints, without starting ss: ss costs about 40-60 ms of CPU per
call, mostly for things the process list does not need. Which process a socket belongs
to is found by its inode in /proc/<pid>/fd, searched only every few seconds.
"""
from __future__ import annotations

import os
import socket
import struct
import time

NETLINK_SOCK_DIAG = 4
SOCK_DIAG_BY_FAMILY = 20
NLM_F_REQUEST = 0x1
NLM_F_DUMP = 0x300
NLMSG_ERROR = 2
NLMSG_DONE = 3
INET_DIAG_INFO = 2

_NLMSG_HEADER = struct.Struct("=IHHII")
# family, protocol, ext, pad, states, then the inet_diag_sockid (48 bytes, left zero).
_REQUEST = struct.Struct("=BBBBI48x")
# family, state, timer, retrans, sockid (48), expires, rqueue, wqueue, uid, inode
_DIAG_MSG = struct.Struct("=BBBB48xIIIII")
_RTATTR = struct.Struct("=HH")
# struct tcp_info: bytes_acked at 120, bytes_received at 128, bytes_sent at 200 (4.19+).
_BYTES_ACKED = 120
_BYTES_RECEIVED = 128
_BYTES_SENT = 200

# How often /proc is searched for the processes that own the sockets.
OWNER_RESCAN_SECONDS = 5.0


def _request(family: int, seq: int) -> bytes:
    body = _REQUEST.pack(family, socket.IPPROTO_TCP, 1 << (INET_DIAG_INFO - 1), 0, 0xFFFFFFFF)
    return _NLMSG_HEADER.pack(_NLMSG_HEADER.size + len(body), SOCK_DIAG_BY_FAMILY,
                              NLM_F_REQUEST | NLM_F_DUMP, seq, 0) + body


def parse_dump(data: bytes, sockets: dict[int, int]) -> bool:
    """Adds inode -> bytes sent + received for every socket in one netlink reply to
    `sockets`. True once the dump is complete."""
    offset = 0
    while offset + _NLMSG_HEADER.size <= len(data):
        length, kind, _flags, _seq, _pid = _NLMSG_HEADER.unpack_from(data, offset)
        if length < _NLMSG_HEADER.size:
            return True
        if kind == NLMSG_DONE:
            return True
        if kind == NLMSG_ERROR:
            raise OSError("sock_diag request refused")
        body = offset + _NLMSG_HEADER.size
        end = offset + length
        if kind == SOCK_DIAG_BY_FAMILY and body + _DIAG_MSG.size <= end:
            inode = _DIAG_MSG.unpack_from(data, body)[-1]
            attr = body + _DIAG_MSG.size
            while attr + _RTATTR.size <= end:
                attr_len, attr_type = _RTATTR.unpack_from(data, attr)
                if attr_len < _RTATTR.size:
                    break
                if attr_type == INET_DIAG_INFO:
                    info = data[attr + _RTATTR.size:attr + attr_len]
                    if len(info) >= _BYTES_RECEIVED + 8:
                        received = struct.unpack_from("=Q", info, _BYTES_RECEIVED)[0]
                        if len(info) >= _BYTES_SENT + 8:
                            sent = struct.unpack_from("=Q", info, _BYTES_SENT)[0]
                        else:
                            sent = struct.unpack_from("=Q", info, _BYTES_ACKED)[0]
                        if inode:
                            sockets[inode] = sent + received
                attr += (attr_len + 3) & ~3
        offset += (length + 3) & ~3
    return False


def tcp_socket_bytes() -> dict[int, int]:
    """inode -> bytes sent + received of every TCP socket (IPv4 and IPv6).
    Raises OSError where the kernel has no sock_diag."""
    sockets: dict[int, int] = {}
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_SOCK_DIAG) as diag:
        diag.settimeout(2)
        for seq, family in enumerate((socket.AF_INET, socket.AF_INET6), start=1):
            diag.send(_request(family, seq))
            while not parse_dump(diag.recv(1 << 16), sockets):
                pass
    return sockets


def socket_owners(proc_base: str = "/proc") -> dict[int, int]:
    """socket inode -> pid of every socket in the processes whose fds can be read."""
    owners: dict[int, int] = {}
    try:
        pids = [name for name in os.listdir(proc_base) if name.isdigit()]
    except OSError:
        return owners
    for pid in pids:
        fd_dir = f"{proc_base}/{pid}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"{fd_dir}/{fd}")
            except OSError:
                continue
            if target.startswith("socket:["):
                try:
                    owners[int(target[8:-1])] = int(pid)
                except ValueError:
                    continue
    return owners


class TcpSocketReader:
    """(pid or None, bytes) per socket inode; the owners are searched every
    OWNER_RESCAN_SECONDS. A socket opened in between counts once the search finds it."""

    def __init__(self, rescan_seconds: float = OWNER_RESCAN_SECONDS):
        self._rescan_seconds = rescan_seconds
        self._owners: dict[int, int] = {}
        self._next_rescan: float | None = None

    def read(self) -> dict[int, tuple[int | None, int]]:
        sockets = tcp_socket_bytes()
        now = time.monotonic()
        if self._next_rescan is None or now >= self._next_rescan:
            self._owners = socket_owners()
            self._next_rescan = now + self._rescan_seconds
        return {inode: (self._owners.get(inode), total) for inode, total in sockets.items()}


def available() -> bool:
    try:
        tcp_socket_bytes()
    except OSError:
        return False
    return True

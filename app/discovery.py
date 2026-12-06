"""Finding Lintask servers in the local network, so nobody has to look up an IP address.

The server answers a UDP question on its own port number with its name and TCP port.
The question goes out as a broadcast; when nothing answers, it is asked again at every
address of the local networks, because a strict firewall on the searching computer may
drop answers to a broadcast (they come from an address the question wasn't sent to).
Free of Qt, because the headless server uses it. The question is padded and the answer
is never longer than the question, so the server can't be abused to amplify traffic.
"""
from __future__ import annotations

import collections
import ipaddress
import json
import select
import socket
import threading
import time
from typing import NamedTuple

import psutil

MAGIC = b"LINTASK-DISCOVER-1"
# Every question has this size; anything shorter is ignored.
REQUEST_SIZE = 256
MAX_NAME_LENGTH = 64
DEFAULT_TIMEOUT = 1.5
# Networks up to this size (a /22, 1022 addresses) are asked address by address.
MIN_PREFIX_FOR_SWEEP = 22


def request_packet() -> bytes:
    return MAGIC.ljust(REQUEST_SIZE, b"\0")


def answer_packet(name: str, tcp_port: int, request: bytes) -> bytes | None:
    """The answer to `request`, or None when it is no discovery question."""
    if len(request) < REQUEST_SIZE or not request.startswith(MAGIC):
        return None
    answer = json.dumps({"service": "lintask", "name": name[:MAX_NAME_LENGTH],
                         "port": int(tcp_port)}, separators=(",", ":")).encode()
    return answer if len(answer) <= len(request) else None


def parse_answer(data: bytes, address: str) -> dict | None:
    """A server found from one answer, or None for anything else on that port."""
    try:
        answer = json.loads(data.decode("utf-8"))
        port = answer["port"]
        name = answer["name"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(answer, dict) or answer.get("service") != "lintask" \
            or not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536 \
            or not isinstance(name, str):
        return None
    # No control characters in a label of the settings page.
    name = "".join(char for char in name[:MAX_NAME_LENGTH] if char.isprintable()) or address
    return {"name": name, "host": address, "port": port}


class DiscoveryResponder(threading.Thread):
    """Answers discovery questions until stop(). Binding fails with OSError in __init__,
    e.g. when another Lintask server already answers on this port."""

    def __init__(self, port: int, tcp_port: int | None = None, name: str | None = None):
        super().__init__(name="lintask-discovery", daemon=True)
        self._tcp_port = tcp_port or port
        self._name = name or socket.gethostname()
        self._stop_event = threading.Event()
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self._socket.bind(("", port))
            self._socket.settimeout(0.5)
        except OSError:
            self._socket.close()
            raise

    def run(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    data, sender = self._socket.recvfrom(REQUEST_SIZE * 2)
                except socket.timeout:
                    continue
                except OSError:
                    if self._stop_event.is_set():
                        return
                    continue
                answer = answer_packet(self._name, self._tcp_port, data)
                if answer is not None:
                    try:
                        self._socket.sendto(answer, sender)
                    except OSError:
                        pass
        finally:
            self._socket.close()

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(2)


class SearchTargets(NamedTuple):
    broadcasts: list[str]  # asked first, all at once
    addresses: list[str]   # asked one by one when no broadcast found anything
    own: set[str]          # this computer's IPv4 addresses


def _default_interfaces() -> set[str]:
    """Interfaces with a default route: their network is most likely the home network."""
    try:
        with open("/proc/net/route", encoding="ascii") as routes:
            return {line.split()[0] for line in routes.readlines()[1:]
                    if len(line.split()) > 1 and line.split()[1] == "00000000"}
    except OSError:
        return set()


def _known_neighbors() -> list[str]:
    """Addresses this computer talked to recently (complete ARP entries): asked first,
    because a question to them doesn't wait for address resolution."""
    try:
        with open("/proc/net/arp", encoding="ascii") as table:
            return [fields[0] for fields in (line.split() for line in table.readlines()[1:])
                    if len(fields) >= 3 and fields[2] == "0x2"]
    except OSError:
        return []


def _search_targets() -> SearchTargets:
    broadcasts = {"255.255.255.255"}
    own = set()
    networks = []
    default_interfaces = _default_interfaces()
    for interface, addresses in psutil.net_if_addrs().items():
        for address in addresses:
            if address.family != socket.AF_INET:
                continue
            own.add(address.address)
            ip = ipaddress.ip_address(address.address)
            if ip.is_loopback or ip.is_link_local or not address.netmask:
                continue
            network = ipaddress.ip_network(f"{address.address}/{address.netmask}", strict=False)
            broadcasts.add(address.broadcast or str(network.broadcast_address))
            if ip.is_private and network.prefixlen >= MIN_PREFIX_FOR_SWEEP:
                networks.append((interface not in default_interfaces, network))
    addresses = []
    seen = set(own) | broadcasts
    candidates = [ipaddress.ip_address(neighbor) for neighbor in _known_neighbors()]
    networks.sort(key=lambda entry: entry[0])
    # Known neighbors of these networks first, then the rest, the home network first.
    candidates = [neighbor for neighbor in candidates
                  if any(neighbor in network for _, network in networks)]
    for _, network in networks:
        candidates.extend(network.hosts())
    for candidate in map(str, candidates):
        if candidate not in seen:
            seen.add(candidate)
            addresses.append(candidate)
    return SearchTargets(sorted(broadcasts - own), addresses, own)


def _ask(sock: socket.socket, targets: list[str], port: int, deadline: float,
         found: dict, ignore: set[str]) -> None:
    """Sends the question to every target and collects answers until the deadline.
    Never blocks on a full send buffer: questions to addresses that are still being
    resolved fill it, and the answers that already arrive are read meanwhile."""
    packet = request_packet()
    pending = collections.deque(targets)
    while (remaining := deadline - time.monotonic()) > 0:
        while pending:
            try:
                sock.sendto(packet, (pending[0], port))
            except BlockingIOError:
                break
            except OSError:
                pass  # e.g. an interface without a route
            pending.popleft()
        readable, _, _ = select.select([sock], [sock] if pending else [], [], remaining)
        while readable:
            try:
                data, (address, _port) = sock.recvfrom(4096)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break  # e.g. "connection refused" from an address without a server
            if address in ignore:
                continue
            server = parse_answer(data, address)
            if server is not None:
                found[(server["host"], server["port"])] = server


def discover_servers(port: int, timeout: float = DEFAULT_TIMEOUT,
                     include_own: bool = False) -> list[dict]:
    """Lintask servers in the local network, sorted by name. Asks by broadcast for
    `timeout` seconds and, if nothing answered, every address of the local networks for
    twice as long. Servers on this computer are left out unless include_own is set."""
    targets = _search_targets()
    ignore = set() if include_own else targets.own
    found: dict[tuple[str, int], dict] = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setblocking(False)
        _ask(sock, targets.broadcasts, port, time.monotonic() + timeout, found, ignore)
        if not found and targets.addresses:
            _ask(sock, targets.addresses, port, time.monotonic() + 2 * timeout, found, ignore)
    return sorted(found.values(), key=lambda server: (server["name"].lower(), server["host"]))

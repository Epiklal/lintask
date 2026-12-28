"""Headless monitoring server for the desktop Task Manager client."""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import ipaddress
import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.discovery import DiscoveryResponder
from app.history import HistoryService, parse_range_query, parse_smart_query
from app.i18n import N_, language_override, tr
from app.smart_info import history_key

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8765
# Benchmark requests are tiny JSON objects; anything bigger is refused.
MAX_REQUEST_BYTES = 16 * 1024
MAX_BENCHMARK_SECONDS = 300
MAX_PRIME_LIMIT = 10_000_000
MAX_DISK_SIZE_MIB = 4096
MAX_DISK_RUNS = 9
_BENCHMARK_LABELS = {"cpu": N_("CPU"), "memory": N_("Memory"), "gpu": N_("GPU"), "disk": N_("Disk")}
# Clients from before the language switch send no language and expect German.
_LEGACY_CLIENT_LANGUAGE = "de"
# Process fields that clients before them reject inside a process row.
_NEWER_PROCESS_FIELDS = ("swap_mb", "disk_mb_s", "net_mbit_s")
# Parallel clients share one collection instead of each starting their own.
SNAPSHOT_CACHE_SECONDS = 0.25
# Parts of a snapshot that change slowly or cost the most are collected at most this
# often, however often clients ask; the graphs (CPU, memory, GPU, disks, network) are
# fresh in every snapshot. The process list costs the most: every process is read from
# /proc and `ss` runs for the network column.
PROCESS_LIST_SECONDS = 1.0
DOCKER_SECONDS = 2.0
SERVICES_SECONDS = 5.0
AUTOSTART_SECONDS = 30.0
# Read instead of --token, because a command line is visible to every user in `ps`.
TOKEN_ENV = "LINTASK_SERVER_TOKEN"
MIN_TOKEN_LENGTH = 16
# Access codes of a server started from the window: easy to read out and type on the
# other computer (no 0/O or 1/I), 16 characters of 32 = 80 bits.
ACCESS_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
ACCESS_CODE_LENGTH = 16
# A server started from the window prints this once it accepts connections.
READY_LINE = "LINTASK-SERVER-READY"
EXIT_PORT_IN_USE = 3


def new_access_code() -> str:
    return "".join(secrets.choice(ACCESS_CODE_ALPHABET) for _ in range(ACCESS_CODE_LENGTH))


def normalize_access_code(text: str) -> str:
    """An access code as typed, in any case and with or without dashes and spaces."""
    return "".join(text.split()).replace("-", "").upper()


def format_access_code(code: str) -> str:
    """ABCD-EFGH-JKLM-NPQR: groups of four are easier to read out and compare."""
    return "-".join(code[index:index + 4] for index in range(0, len(code), 4))


class BenchmarkBusyError(Exception):
    """Another benchmark is still running on this server."""


def make_benchmark_runner(list_disks, worker_class):
    """Returns the function that serves benchmark requests. One benchmark at a time;
    the disks and the worker are parameters so this works without Qt in the tests."""
    benchmark_lock = threading.Lock()

    def run_benchmark(request: dict) -> dict:
        with language_override(str(request.get("language", _LEGACY_CLIENT_LANGUAGE))):
            return _run_benchmark(request)

    def _run_benchmark(request: dict) -> dict:
        kind = request.get("kind")
        if kind not in _BENCHMARK_LABELS:
            raise ValueError(tr("Unknown benchmark"))
        # Clamp everything a client can send, so a request can't keep the server
        # busy for days or spawn thousands of threads.
        cpu_count = os.cpu_count() or 1
        cpu_threads = min(max(int(request.get("cpu_threads", 1)), 1), cpu_count)
        cpu_seconds = min(max(int(request.get("cpu_seconds", 30)), 1), MAX_BENCHMARK_SECONDS)
        cpu_max_prime = min(max(int(request.get("cpu_max_prime", 1_000_000)), 100),
                            MAX_PRIME_LIMIT)
        disk_size_mib = min(max(int(request.get("disk_size_mib", 1024)), 16), MAX_DISK_SIZE_MIB)
        disk_runs = min(max(int(request.get("disk_runs", 5)), 1), MAX_DISK_RUNS)
        # The disk test writes a test file of up to MAX_DISK_SIZE_MIB: only into a mount
        # point of a physical disk, never into an arbitrary client-chosen directory.
        allowed_dirs = [mount for disk in list_disks()
                        for mount in disk.get("mountpoints") or []]
        disk_directory = request.get("disk_directory")
        if disk_directory not in allowed_dirs:
            if kind == "disk" and disk_directory:
                raise ValueError(tr("Target not allowed: {directory}", directory=disk_directory))
            disk_directory = allowed_dirs[0] if allowed_dirs else None
        label = tr(_BENCHMARK_LABELS[kind])
        # A missing tool is a result like on the local page, not an error: the client
        # shows it in the test's row and goes on with the other tests.
        missing_tool = getattr(worker_class, "missing_tool", None)
        command = missing_tool(kind) if missing_tool else None
        if command:
            return {"label": label, "result": tr("Not available"),
                    "details": tr("{command} is not installed on the server", command=command)}
        if not benchmark_lock.acquire(blocking=False):
            raise BenchmarkBusyError(tr("A benchmark is already running on the server"))
        try:
            worker = worker_class(
                [kind], cpu_threads, cpu_seconds, cpu_max_prime, disk_directory,
                disk_size_mib=disk_size_mib, disk_runs=disk_runs)
            result, details = getattr(worker, f"_run_{kind}")()
        finally:
            benchmark_lock.release()
        response = {"label": label, "result": result, "details": details}
        # The single tests of the disk benchmark; older clients only show the summary.
        rows = getattr(worker, "disk_rows", None)
        if kind == "disk" and rows:
            response["rows"] = [list(row) for row in rows]
        return response

    return run_benchmark


def at_most_every(seconds: float, read):
    """read(), at most once per `seconds`; in between its last result. Not locked: it is
    only called from the collection that shared_snapshot runs under its lock."""
    last_value = None
    read_at = 0.0

    def get():
        nonlocal last_value, read_at
        if last_value is None or time.monotonic() - read_at >= seconds:
            last_value = read()
            read_at = time.monotonic()
        return last_value

    return get


def shared_snapshot(collect, max_age: float = SNAPSHOT_CACHE_SECONDS):
    """Returns `collect` behind one lock: the workers it uses keep state between calls and
    the server handles every request in its own thread. A failed collection is not kept."""
    lock = threading.Lock()
    # Always the same thread: psutil keeps the last CPU times per thread, so in the threads
    # of the requests the CPU load was 0 % whenever clients asked at the same time.
    collector = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lintask-snapshot")
    cached = None
    collected_at = 0.0

    def snapshot() -> dict:
        nonlocal cached, collected_at
        with lock:
            if cached is None or time.monotonic() - collected_at >= max_age:
                cached = collector.submit(collect).result()
                collected_at = time.monotonic()
            return cached

    return snapshot


class HardwareCache:
    """SMART values and the memory modules of the server, read in a thread of their own:
    smartctl and dmidecode go through sudo and can take seconds, which no snapshot waits for.

    The readers are passed in, so the tests need neither sudo nor real disks."""

    def __init__(self, devices: list[str], read_smart, read_dmi, ready,
                 interval: float = 60.0, retry: float = 5.0):
        self._devices = devices
        self._read_smart = read_smart
        self._read_dmi = read_dmi
        self._ready = ready
        self._interval = interval
        self._retry = retry
        self._lock = threading.Lock()
        self._smart: dict[str, dict] = {}
        self._dmi_text: str | None = None
        self._is_ready = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Called with (history key, reading) for each disk that could be read; set by
        # whoever records the SMART history.
        self.on_reading = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="lintask-hardware", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def refresh(self) -> None:
        is_ready = bool(self._ready())
        smart = {}
        for device in self._devices:
            if self._stop.is_set():
                return
            try:
                smart[device] = self._read_smart(device) or {}
            except Exception:  # noqa: BLE001 - one broken disk must not end the thread
                smart[device] = {}
        try:
            dmi_text = self._read_dmi()
        except Exception:  # noqa: BLE001
            dmi_text = None
        with self._lock:
            self._smart = smart
            self._dmi_text = dmi_text
            self._is_ready = is_ready
        if self.on_reading is not None:
            for device, reading in smart.items():
                try:
                    self.on_reading(history_key(device, reading), reading)
                except Exception:  # noqa: BLE001 - a full disk must not end the thread
                    traceback.print_exc()

    def _run(self) -> None:
        while not self._stop.is_set():
            self.refresh()
            # Nothing readable yet: notice a setup that runs on the server right now.
            self._stop.wait(self._interval if self.ready else self._retry)

    @property
    def ready(self) -> bool:
        """Whether the hardware setup was done on the server, as of the last refresh."""
        with self._lock:
            return self._is_ready

    def smart(self, device: str) -> dict:
        """The reading as it is sent to clients: without the serial number, which only
        files the history on this computer."""
        with self._lock:
            reading = dict(self._smart.get(device) or {})
        reading.pop("serial", None)
        return reading

    def history_key(self, device: str) -> str | None:
        """What the SMART history files this disk under; None for an unknown device."""
        with self._lock:
            if device not in self._devices:
                return None
            return history_key(device, self._smart.get(device) or {})

    @property
    def dmi_text(self) -> str | None:
        with self._lock:
            return self._dmi_text


def startup_warnings(host: str, token: str | None) -> list[str]:
    warnings = []
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if not loopback:
        warnings.append(tr("WARNING: The connection is not encrypted. Anyone on the network path "
                           "can read the data and the access token. On untrusted networks start "
                           "with --host 127.0.0.1 and connect through an SSH tunnel."))
    if token and len(token) < MIN_TOKEN_LENGTH:
        warnings.append(tr("WARNING: The access token is shorter than {length} characters and "
                           "easy to guess.", length=MIN_TOKEN_LENGTH))
    return warnings


class MonitoringHandler(BaseHTTPRequestHandler):
    monitor: object
    snapshot: object
    token: str | None
    benchmark: object
    history: object = None
    # Device name -> the key its SMART history is filed under (HardwareCache.history_key).
    smart_key: object = None
    # The token is an access code: case, dashes and spaces of what is sent don't count.
    accept_codes = False
    # Slow or idle clients can't hold a server thread forever.
    timeout = 30

    def _authorized(self) -> bool:
        token = type(self).token
        if not token:
            return True  # only when started with --no-auth
        supplied = self.headers.get("Authorization", "")
        if type(self).accept_codes and supplied.startswith("Bearer "):
            supplied = "Bearer " + normalize_access_code(supplied[len("Bearer "):])
        # Constant-time comparison, so the token can't be guessed byte by byte.
        return secrets.compare_digest(supplied.encode("utf-8", "replace"),
                                      f"Bearer {token}".encode("utf-8"))

    def _send_history(self, query: str) -> None:
        if not self._authorized():
            self._send_json({"error": "unauthorized"}, 401)
            return
        store = type(self).history
        if store is None:
            self._send_json({"error": N_("This server does not record a history")}, 503)
            return
        try:
            seconds = parse_range_query(query)
        except ValueError:
            self._send_json({"error": N_("Invalid history range")}, 400)
            return
        try:
            self._send_json(store.query(seconds))
        except sqlite3.Error:
            traceback.print_exc()
            self._send_json({"error": N_("Could not read the history")}, 500)

    def _send_smart_history(self, query: str) -> None:
        if not self._authorized():
            self._send_json({"error": "unauthorized"}, 401)
            return
        store, smart_key = type(self).history, type(self).smart_key
        if store is None or smart_key is None:
            self._send_json({"error": N_("This server does not record a history")}, 503)
            return
        try:
            device, seconds = parse_smart_query(query)
        except ValueError:
            self._send_json({"error": N_("Invalid history range")}, 400)
            return
        key = smart_key(device)
        if key is None:
            self._send_json({"error": N_("The server does not know this disk")}, 400)
            return
        try:
            self._send_json(store.query_smart(key, seconds))
        except sqlite3.Error:
            traceback.print_exc()
            self._send_json({"error": N_("Could not read the history")}, 500)

    def do_GET(self) -> None:  # noqa: N802 (HTTP handler override)
        path, _, query = self.path.partition("?")
        if path == "/api/v1/history":
            self._send_history(query)
            return
        if path == "/api/v1/smart-history":
            self._send_smart_history(query)
            return
        if self.path != "/api/v1/snapshot":
            self._send_json({"error": "not found"}, 404)
            return
        if not self._authorized():
            self._send_json({"error": "unauthorized"}, 401)
            return
        try:
            snapshot = type(self).snapshot()
        except Exception:
            # The cause goes to the server's log, not to the client.
            traceback.print_exc()
            self._send_json({"error": N_("Could not read the system data")}, 500)
            return
        payload = {
            "version": 1,
            "timestamp": time.time(),
            "hostname": socket.gethostname(),
        }
        payload.update(snapshot)
        self._send_json(payload)

    def do_POST(self) -> None:  # noqa: N802 (HTTP handler override)
        if self.path != "/api/v1/benchmark":
            self._send_json({"error": "not found"}, 404)
            return
        if not self._authorized():
            self._send_json({"error": "unauthorized"}, 401)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if not 0 < length <= MAX_REQUEST_BYTES:
            self._send_json({"error": "invalid request size"}, 413)
            return
        try:
            request = json.loads(self.rfile.read(length))
            if not isinstance(request, dict):
                raise ValueError("request must be a JSON object")
            result = type(self).benchmark(request)
            self._send_json(result)
        except BenchmarkBusyError as error:
            self._send_json({"error": str(error)}, 409)
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError, OSError,
                subprocess.SubprocessError) as error:
            self._send_json({"error": str(error)}, 400)

    def log_message(self, format: str, *args) -> None:
        return

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, separators=(",", ":"), default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


class _MonitoringServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address) -> None:
        # A client that hangs up before the answer is out (window closed, its timeout ran
        # out) is nothing to report; without this every such request puts a traceback
        # into the journal.
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


def _stop_on_signal(_signal_number, _frame) -> None:
    # Ends serve_forever() the same way as Ctrl+C, so everything is closed cleanly.
    raise KeyboardInterrupt


def _exit_with_parent() -> None:
    """A server started from the window ends with it, also when the window crashes."""
    parent = os.getppid()
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        libc.prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except (OSError, AttributeError):
        pass
    if os.getppid() != parent:  # the window ended before prctl
        raise SystemExit(0)


def run_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
               token: str | None = None, show_token: bool = True,
               record_history: bool = True, discovery: bool = True,
               managed: bool = False) -> None:
    """managed: started by the Lintask window, which records the history itself, ends
    the server with SIGTERM and gave it an access code instead of a token."""
    if managed:
        _exit_with_parent()
        signal.signal(signal.SIGTERM, _stop_on_signal)
    from app.system_info import (
        AutostartEntry,
        CcdPowerMonitor,
        CpuPowerMonitor,
        DockerWorker,
        GpuSystemMonitor,
        ProcessWorker,
        get_cpu_model_name,
        _smartctl_disk_stats,
        disk_io_counters_per_device,
        get_cpu_temperatures,
        get_primary_network_info,
        get_ram_temperature,
        list_physical_disks,
        list_autostart_entries,
        list_gpus,
        list_hardware_sensors,
        list_ram_sensors,
        poll_gpus, shared_drm_reading,
        ram_speed_from_dmi,
        read_dmi_memory,
        system_snapshot,
    )
    from app.hardware_setup import hardware_readable
    from app.vm_info import VmWorker
    from app.memory_info import parse_dmi_memory, read_meminfo, read_swaps
    from pages.services_page import ServiceListWorker
    from pages.benchmarks_page import BenchmarkWorker

    # One monitor per GPU; the first one also serves older clients as "gpu".
    gpu_monitors = [GpuSystemMonitor(gpu) for gpu in list_gpus()] or [GpuSystemMonitor({})]
    MonitoringHandler.monitor = gpu_monitors[0]
    MonitoringHandler.snapshot = system_snapshot
    process_worker = ProcessWorker()
    docker_worker = DockerWorker()
    vm_worker = VmWorker()
    service_worker = ServiceListWorker()
    cpu_power_monitor = CpuPowerMonitor()
    ccd_power_monitor = CcdPowerMonitor()
    hardware = HardwareCache(
        [disk["device"] for disk in list_physical_disks()],
        read_smart=lambda device: _smartctl_disk_stats(device, use_sudo=False),
        read_dmi=read_dmi_memory,
        ready=hardware_readable,
    )

    def memory_hardware() -> dict | None:
        parsed = parse_dmi_memory(hardware.dmi_text) if hardware.dmi_text else None
        return asdict(parsed) if parsed and parsed.slots_total else None

    def process_list() -> tuple[list[dict], dict]:
        process_worker._sync_process_table()
        processes = [asdict(row) for row in process_worker._collect_rows()]
        # Older clients refuse a row with a field they don't know, so newer fields travel
        # separately, by PID.
        process_extras = {}
        for row in processes:
            process_extras[str(row["pid"])] = {
                key: row.pop(key) for key in _NEWER_PROCESS_FIELDS
            }
        return processes, process_extras

    def docker_list() -> tuple[list[dict], str]:
        rows, error = docker_worker._collect_rows()
        return [asdict(row) for row in rows], error

    slow_processes = at_most_every(PROCESS_LIST_SECONDS, process_list)
    slow_docker = at_most_every(DOCKER_SECONDS, docker_list)
    slow_services = at_most_every(SERVICES_SECONDS, service_worker._fetch)
    slow_autostart = at_most_every(
        AUTOSTART_SECONDS, lambda: [asdict(entry) for entry in list_autostart_entries()])

    def full_snapshot() -> dict:
        processes, process_extras = slow_processes()
        docker_rows, docker_error = slow_docker()
        # None: no Proxmox host, so the client hides its VMs tab.
        vm_rows, vm_error = vm_worker._collect_rows() if vm_worker.available() else (None, "")
        gpus = poll_gpus(gpu_monitors, shared_drm_reading())
        cpu_power = cpu_power_monitor.poll_watts()
        cpu_power_reason = cpu_power_monitor.unavailable_reason()
        cpu_temps = get_cpu_temperatures()
        system = system_snapshot()
        disks = list_physical_disks()
        for disk in disks:
            disk["smart"] = hardware.smart(disk["device"])
        io_counters = disk_io_counters_per_device()
        ram_temp_c, ram_temp_count = get_ram_temperature()
        return {
            "system": system,
            "cpu_model": get_cpu_model_name(),
            "cpu_temp_c": max(cpu_temps, default=None),
            "cpu_temps_c": cpu_temps,
            "cpu_power_w": cpu_power,
            "cpu_powers_w": cpu_power_monitor.cpu_watts,
            "cpu_cores_power_w": cpu_power_monitor.cores_watts,
            "ccd_powers_w": ccd_power_monitor.ccd_watts(system.get("ccd_cpus") or []),
            "cpu_power_reason": cpu_power_reason,
            "gpu": gpus[0],
            "gpus": gpus,
            "processes": processes,
            "process_extras": process_extras,
            "sensors": list_hardware_sensors(),
            "ram_sensors": list_ram_sensors(),
            "services": slow_services(),
            "docker": docker_rows,
            "docker_error": docker_error,
            "vms": None if vm_rows is None else [asdict(row) for row in vm_rows],
            "vms_error": vm_error,
            "autostart": slow_autostart(),
            "disks": disks,
            "disk_io": {disk["device"]: io_counters[disk["device"]]
                        for disk in disks if disk["device"] in io_counters},
            "network": get_primary_network_info(),
            "ram_speed_mhz": ram_speed_from_dmi(hardware.dmi_text),
            "ram_temp_c": ram_temp_c,
            "ram_temp_sensor_count": ram_temp_count,
            "memory_hardware": memory_hardware(),
            "meminfo": read_meminfo(),
            "swaps": [asdict(device) for device in read_swaps()],
            # False: the server lacks the hardware setup for SMART and RAM.
            "hardware_ready": hardware.ready,
        }

    MonitoringHandler.snapshot = shared_snapshot(full_snapshot)
    MonitoringHandler.benchmark = make_benchmark_runner(list_physical_disks, BenchmarkWorker)
    MonitoringHandler.token = token
    MonitoringHandler.accept_codes = managed
    try:
        server = _MonitoringServer((host, port), MonitoringHandler)
    except OSError as error:
        print(tr("The server could not use port {port}: {error}", port=port,
                 error=error.strerror or error), file=sys.stderr, flush=True)
        raise SystemExit(EXIT_PORT_IN_USE) from None
    # After the port is ours: a server that can't start must not leave a recorder behind.
    # The window records the history itself, its server only reads the same file.
    history = HistoryService(recording=not managed) if record_history else None
    MonitoringHandler.history = history.store if history else None
    MonitoringHandler.smart_key = hardware.history_key
    if history and history.store is not None and not managed:
        hardware.on_reading = history.store.record_smart
    hardware.start()
    responder = _start_discovery(host, port) if discovery else None
    display_host = host if host not in ("0.0.0.0", "::") else local_ip()
    print(tr("Lintask server running on http://{host}:{port}", host=display_host, port=port), flush=True)
    if token and show_token:
        print(tr("Access token: {token}", token=token), flush=True)
    elif token:
        # The output usually ends up in the journal, a token you chose stays out of it.
        print(tr("Access token: your own (not shown)"), flush=True)
    else:
        print(tr("WARNING: Server is running WITHOUT an access token (--no-auth). Anyone "
                 "who can reach this port can read all data and start benchmarks."),
              flush=True)
    for warning in startup_warnings(host, token):
        print(warning, flush=True)
    if not hardware_readable():
        print(tr("Note: SMART and memory details are not set up on this computer. Run "
                 "\"lintask --setup-hardware\" once as the user the server runs as."),
              flush=True)
    if managed:
        print(READY_LINE, flush=True)
    else:
        print(tr("Press Ctrl+C to quit"), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(tr("\nServer is shutting down."), flush=True)
    finally:
        server.server_close()
        hardware.stop()
        if responder:
            responder.stop()
        if history:
            MonitoringHandler.history = None
            history.shutdown()


def _start_discovery(host: str, port: int) -> DiscoveryResponder | None:
    """Lets other computers find this server, unless it only listens on this computer."""
    try:
        if ipaddress.ip_address(host).is_loopback:
            return None
    except ValueError:
        if host == "localhost":
            return None
    try:
        responder = DiscoveryResponder(port)
    except OSError as error:
        print(tr("Other computers can't search for this server: {error}",
                 error=error.strerror or error), flush=True)
        return None
    responder.start()
    return responder


def local_ip() -> str:
    """The address other computers in the network most likely reach this one at."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))
            return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def server_from_args(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=tr("Lintask monitoring server"))
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--token", help=tr("Your own bearer token, visible to all users in the process list; "
                                "better set {variable} (otherwise one is generated)",
                                variable=TOKEN_ENV))
    parser.add_argument("--generate-token", action="store_true",
                        help=tr("Generate a random access token (default)"))
    parser.add_argument("--no-auth", action="store_true",
                        help=tr("Start without an access token (only on trusted networks!)"))
    parser.add_argument("--no-history", action="store_true",
                        help=tr("Do not record a history of the system values"))
    parser.add_argument("--no-discovery", action="store_true",
                        help=tr("Do not answer when another computer searches the network"))
    # Used by the Lintask window for its "Share this PC" switch.
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    # Removed in any case, so the programs the server starts don't inherit it.
    env_token = os.environ.pop(TOKEN_ENV, "")
    if args.no_auth and args.token:
        parser.error(tr("--no-auth and --token are mutually exclusive"))
    if args.no_auth and env_token:
        parser.error(tr("--no-auth and {variable} are mutually exclusive", variable=TOKEN_ENV))
    own_token = args.token or env_token
    # A token is always required unless explicitly disabled.
    token = None if args.no_auth else (own_token or secrets.token_urlsafe(24))
    if args.managed and not own_token:
        parser.error(tr("--managed needs an access code in {variable}", variable=TOKEN_ENV))
    if args.managed:
        own_token = token = normalize_access_code(own_token)
    run_server(args.host, args.port, token, show_token=not own_token,
               record_history=not args.no_history, discovery=not args.no_discovery,
               managed=args.managed)

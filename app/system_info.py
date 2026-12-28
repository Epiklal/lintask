"""psutil helpers. All per-process CPU sampling is non-blocking (interval=None)
so the process list never stalls the UI thread, no matter how many processes exist.
"""
from __future__ import annotations

import copy
import ctypes
import fcntl
import functools
import glob
import json
import os
import platform
import pwd
import re
import shlex
import shutil
import socket
import struct
import subprocess
import threading
import time
from dataclasses import dataclass

import psutil
from PySide6.QtCore import QThread, Signal

from app.hardware_setup import smart_helper, sudo_helper
from app import nvml, tcp_diag
from app.i18n import N_
from app.login_autostart import autostart_dir
from app.smart_info import parse_smartctl

# A leftover nvidia-smi is useless while nouveau drives the card (no NVIDIA module).
_NVIDIA_SMI = (shutil.which("nvidia-smi")
               if os.path.isdir("/proc/driver/nvidia") or not os.path.isdir("/sys/module/nouveau")
               else None)

# NVIDIA cards are read through NVML (app/nvml.py) where the driver's library loads, and
# through nvidia-smi otherwise. Each nvidia-smi start costs about 40 ms of CPU: its
# per-process numbers and dmon samples (engines, PCIe traffic) are then read at most this
# often. The per-process numbers are shared in any case: the process list and the VMs
# tab both want them, and NVML hands each sample out only once.
NVIDIA_SLOW_MAX_AGE = 2.0
_slow_cache_lock = threading.Lock()
_slow_cache: dict[tuple, tuple[float, object]] = {}


def _slow_reading(key: tuple, read):
    """read(), or a copy of its result from a call with the same key within
    NVIDIA_SLOW_MAX_AGE. None and exceptions are passed on and not remembered."""
    with _slow_cache_lock:
        cached = _slow_cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < NVIDIA_SLOW_MAX_AGE:
            return copy.deepcopy(cached[1])
    value = read()
    if value is not None:
        with _slow_cache_lock:
            _slow_cache[key] = (time.monotonic(), copy.deepcopy(value))
    return value


def _nvidia_output(args: list[str], timeout: float) -> str:
    """check_output(args) of an nvidia-smi command, through _slow_reading."""
    return _slow_reading(("nvidia-smi", *args), lambda: subprocess.check_output(
        args, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        stderr=subprocess.DEVNULL))


def clear_nvidia_cache() -> None:
    with _slow_cache_lock:
        _slow_cache.clear()


def _nvml():
    """NVML where NVIDIA cards are read at all (see _NVIDIA_SMI), None to use nvidia-smi."""
    return nvml.load() if _NVIDIA_SMI else None


def _nvml_row(library, index: int) -> dict | None:
    """What _parse_nvidia_row makes of the _NVIDIA_FIELDS row of this GPU, from NVML."""
    result = library.stats(index)
    if result is None:
        return None
    link = library.pcie_link(index)
    if link is not None:
        result["pcie"] = _pcie_link_info(*link)
    else:
        result |= {"pcie": {}, "gtt_used_mb": None, "gtt_total_mb": None}
    return result


_DRM_DRIVER_RE = re.compile(r"^drm-driver:\s+(\S+)", re.MULTILINE)
_DRM_PDEV_RE = re.compile(r"^drm-pdev:\s+(\S+)", re.MULTILINE)
_DRM_CLIENT_ID_RE = re.compile(r"^drm-client-id:\s+(\d+)", re.MULTILINE)
_DRM_VRAM_RE = re.compile(r"^drm-memory-vram:\s+(\d+)\s+KiB")
_DRM_ENGINE_RE = re.compile(r"^drm-engine-([\w-]+):\s+(\d+)\s+ns")
# xe (Intel Arc / Lunar Lake and newer) counts GPU cycles instead of nanoseconds.
_DRM_CYCLES_RE = re.compile(r"^drm-cycles-([\w-]+):\s+(\d+)")
_DRM_TOTAL_CYCLES_RE = re.compile(r"^drm-total-cycles-([\w-]+):\s+(\d+)")
_DRM_CAPACITY_RE = re.compile(r"^drm-engine-capacity-([\w-]+):\s+(\d+)")
# Generic memory keys: vram0 (xe), local0 (i915 Arc), vram (amdgpu). No unit means bytes.
_DRM_RESIDENT_RE = re.compile(r"^drm-resident-((?:vram|local)\d*):\s+(\d+)(?:\s+([KMG]iB))?")
_DRM_UNITS = {None: 1 / 1024, "KiB": 1, "MiB": 1024, "GiB": 1024 * 1024}
# amdgpu: gfx/compute/sdma/enc/dec/jpeg; i915 (Intel): render/copy/video/video-enhance;
# xe (Intel): rcs/ccs/bcs/vcs/vecs.
_GPU_ENGINE_LABELS = {
    "gfx": "3D", "render": "3D", "compute": "Compute", "sdma": N_("Copy"), "dma": N_("Copy"),
    "copy": N_("Copy"), "enc": N_("Video Encode"), "dec": N_("Video Decode"),
    "video": N_("Video Decode"), "video-enhance": N_("Video Processing"), "jpeg": "JPEG",
    "rcs": "3D", "ccs": "Compute", "bcs": N_("Copy"), "vcs": N_("Video Decode"),
    "vecs": N_("Video Processing"),
}
# Engines whose load counts as a process's "GPU %" (3D and compute).
_DRM_MAIN_ENGINES = ("gfx", "render", "compute", "rcs", "ccs")


def _parse_drm_fdinfo(content: str) -> dict:
    """Engine counters and VRAM of one DRM client (one fdinfo file).

    "ns" holds busy nanoseconds (amdgpu/i915), "cycles"/"total_cycles" the xe
    cycle counters and "capacity" the engine count of a class (i915/xe). vram_kib
    is None when the client reports no device-local memory (e.g. an iGPU)."""
    usage = {"ns": {}, "cycles": {}, "total_cycles": {}, "capacity": {}, "vram_kib": None}
    legacy_vram = resident_vram = None
    for line in content.splitlines():
        match = _DRM_ENGINE_RE.match(line)
        if match:
            usage["ns"][match.group(1)] = int(match.group(2))
            continue
        for regex, key in ((_DRM_CYCLES_RE, "cycles"), (_DRM_TOTAL_CYCLES_RE, "total_cycles"),
                           (_DRM_CAPACITY_RE, "capacity")):
            match = regex.match(line)
            if match:
                usage[key][match.group(1)] = int(match.group(2))
                break
        else:
            match = _DRM_VRAM_RE.match(line)
            if match:
                legacy_vram = int(match.group(1))
                continue
            match = _DRM_RESIDENT_RE.match(line)
            if match:
                kib = int(match.group(2)) * _DRM_UNITS[match.group(3)]
                resident_vram = (resident_vram or 0) + kib
    # amdgpu reports both forms for the same memory: count it once.
    usage["vram_kib"] = legacy_vram if legacy_vram is not None else resident_vram
    return usage


def _pcie_link_info(current_speed: str, current_width: str,
                    max_speed: str, max_width: str) -> dict:
    """Normalize PCIe link values and calculate theoretical link capacity."""
    speed_re = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*GT/s", re.IGNORECASE)

    def parse_speed(value: str) -> float | None:
        match = speed_re.search(value)
        if match:
            return float(match.group(1))
        # nvidia-smi gives the generation number ("4") instead of the speed.
        generation = value.strip()
        return _PCIE_GENERATION_SPEEDS.get(int(generation)) if generation.isdigit() else None

    def parse_width(value: str) -> int | None:
        match = re.search(r"\d+", value)
        return int(match.group()) if match else None

    current_gt = parse_speed(current_speed)
    max_gt = parse_speed(max_speed)
    current_lanes = parse_width(current_width)
    max_lanes = parse_width(max_width)
    effective_gt = current_gt or max_gt
    effective_lanes = current_lanes or max_lanes
    bandwidth_gb_s = None
    if effective_gt is not None and effective_lanes is not None:
        efficiency = 0.8 if effective_gt <= 5 else 128 / 130
        bandwidth_gb_s = effective_gt * efficiency * effective_lanes / 8
    return {
        "generation": _pcie_generation(effective_gt),
        "current_speed_gt_s": current_gt,
        "current_width": current_lanes,
        "max_speed_gt_s": max_gt,
        "max_generation": _pcie_generation(max_gt),
        "max_width": max_lanes,
        "bandwidth_gb_s": bandwidth_gb_s,
    }


_PCIE_GENERATION_SPEEDS = {1: 2.5, 2: 5.0, 3: 8.0, 4: 16.0, 5: 32.0, 6: 64.0}


def _pcie_generation(speed_gt_s: float | None) -> str | None:
    generations = {speed: str(gen) for gen, speed in _PCIE_GENERATION_SPEEDS.items()}
    if speed_gt_s is None:
        return None
    closest = min(generations, key=lambda speed: abs(speed - speed_gt_s))
    return f"Gen {generations[closest]}"


# These names key the chart history, in the snapshot too: English, translated for display.
GPU_ENGINE_METRICS = ["3D", "Compute", N_("Copy"), N_("Video Encode"), N_("Video Decode"),
                      "JPEG", N_("Memory Controller")]


# How often all of /proc is searched for new GPU clients. In between, only the file
# descriptors already known to be GPU clients are read again.
_DRM_RESCAN_SECONDS = 5.0


def _read_text(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def _drm_fds_of(pid_str: str) -> list[str]:
    """The fds of one process that are DRM clients (GPU device files).

    A readlink() per fd costs a fraction of opening and reading its fdinfo, and a
    desktop easily has 10,000 fds. Only when the fd links cannot be listed is the
    fdinfo of every fd read instead."""
    fd_dir = f"/proc/{pid_str}/fd"
    try:
        fd_names = os.listdir(fd_dir)
    except OSError:
        fd_names = None
    if fd_names is not None:
        drm_fds = []
        for fd in fd_names:
            try:
                if os.readlink(f"{fd_dir}/{fd}").startswith("/dev/dri/"):
                    drm_fds.append(fd)
            except OSError:
                continue
        return drm_fds
    fdinfo_dir = f"/proc/{pid_str}/fdinfo"
    try:
        fd_names = os.listdir(fdinfo_dir)
    except OSError:
        return []
    return [fd for fd in fd_names if "drm-driver:" in (_read_text(f"{fdinfo_dir}/{fd}") or "")]


def _find_drm_fds() -> dict[str, list[str]]:
    """pid -> DRM client fds of every process that has the GPU open."""
    found: dict[str, list[str]] = {}
    try:
        pid_list = os.listdir("/proc")
    except OSError:
        return found
    for pid_str in pid_list:
        if pid_str.isdigit():
            fds = _drm_fds_of(pid_str)
            if fds:
                found[pid_str] = fds
    return found


def _drm_fdinfo_by_pid(fd_map: dict[str, list[str]] | None = None):
    """(pid, [(fd, fdinfo text), ...]) of every process with DRM clients. With `fd_map`
    (a DrmClientCache.fd_map()) only those fds are read instead of searching /proc."""
    if fd_map is None:
        fd_map = _find_drm_fds()
    for pid_str, fds in fd_map.items():
        entries = []
        for fd in fds:
            content = _read_text(f"/proc/{pid_str}/fdinfo/{fd}")
            # A closed fd whose number now belongs to another file is no client any more.
            if content is not None and "drm-driver:" in content:
                entries.append((fd, content))
        if entries:
            yield pid_str, entries


class DrmClientCache:
    """Remembers which fds are GPU clients, so that a poll reads only those few
    fdinfo files and searches all of /proc only every `rescan_seconds`. A process
    that opens the GPU shows up within that time. Owned by one thread."""

    def __init__(self, rescan_seconds: float = _DRM_RESCAN_SECONDS):
        self._rescan_seconds = rescan_seconds
        self._fd_map: dict[str, list[str]] = {}
        self._next_rescan: float | None = None

    def fd_map(self) -> dict[str, list[str]]:
        now = time.monotonic()
        if self._next_rescan is None or now >= self._next_rescan:
            self._fd_map = _find_drm_fds()
            self._next_rescan = now + self._rescan_seconds
        return self._fd_map

    def forget_duplicates(self, fdinfo: list) -> None:
        """Keeps one fd per DRM client of what was just read from fd_map().

        A process often holds the same client through several fds, and on amdgpu every
        fdinfo read walks all buffers of the client in the kernel: a browser or the
        compositor cost milliseconds each. The other fds are found again on the next
        rescan, should the one kept be closed."""
        for pid_str, entries in fdinfo:
            seen: set[tuple] = set()
            keep = []
            for fd, content in entries:
                key = _drm_client_key(content, fd)
                if key not in seen:
                    seen.add(key)
                    keep.append(fd)
            if pid_str in self._fd_map:
                self._fd_map[pid_str] = keep


def _drm_client_key(content: str, fd: str) -> tuple[str | None, str]:
    """(drm-pdev, drm-client-id) of one fdinfo text: the same for every fd of one client."""
    pdev_match = _DRM_PDEV_RE.search(content)
    client_match = _DRM_CLIENT_ID_RE.search(content)
    return (pdev_match.group(1).lower() if pdev_match else None,
            client_match.group(1) if client_match else f"fd:{fd}")


# How old a reading of the GPU clients may be when another worker asks for it. The
# performance page asks every 0.5 s and must get a fresh one; the process list, the
# Docker tab and the remote server take one of these if it is recent enough.
_DRM_SHARED_MAX_AGE = 0.4


class SharedDrmReading:
    """The fdinfo of every GPU client, read once for all workers that want it.

    The process list, the GPU graphs, the Docker tab and the server mode each read all
    GPU clients by themselves before, each with its own search of /proc. Thread-safe:
    a caller that comes while another one reads waits for that reading."""

    def __init__(self, max_age: float = _DRM_SHARED_MAX_AGE,
                 rescan_seconds: float = _DRM_RESCAN_SECONDS):
        self._max_age = max_age
        self._cache = DrmClientCache(rescan_seconds)
        self._lock = threading.Lock()
        self._last: tuple[float, list] | None = None

    def read(self) -> tuple[float, list]:
        """(monotonic time of the reading, [(pid, [(fd, fdinfo text), ...]), ...])."""
        with self._lock:
            now = time.monotonic()
            if self._last is not None and now - self._last[0] < self._max_age:
                return self._last
            fdinfo = list(_drm_fdinfo_by_pid(self._cache.fd_map()))
            self._cache.forget_duplicates(fdinfo)
            self._last = (now, fdinfo)
            return self._last


_shared_drm: SharedDrmReading | None = None
_shared_drm_lock = threading.Lock()


def shared_drm_reading() -> SharedDrmReading:
    global _shared_drm
    with _shared_drm_lock:
        if _shared_drm is None:
            _shared_drm = SharedDrmReading()
        return _shared_drm


class GpuMonitor:
    """Best-effort per-process GPU usage (core % + VRAM in MB).

    Uses `nvidia-smi` when available (proprietary NVIDIA driver). Otherwise falls
    back to the generic Linux DRM "fdinfo" interface exposed by the kernel for
    amdgpu/i915/xe/nouveau, which is what tools like nvtop rely on for non-NVIDIA
    GPUs. GPU % is derived from the delta of the engine's cumulative busy time
    between two polls, so it only becomes meaningful after the first poll.
    """

    _drm_reading: SharedDrmReading | None = None  # None: search all of /proc on every poll

    def __init__(self):
        self._nvidia = _NVIDIA_SMI
        # pid -> (time, busy ns, xe cycles, xe total cycles)
        self._prev_busy: dict[int, tuple[float, int, int, int]] = {}
        self._backend_available = bool(self._nvidia) or self._probe_drm_fdinfo()
        self._drm_reading = shared_drm_reading()

    def available(self) -> bool:
        return self._backend_available

    @staticmethod
    def _probe_drm_fdinfo() -> bool:
        try:
            for pid_str in os.listdir("/proc"):
                if not pid_str.isdigit():
                    continue
                fdinfo_dir = f"/proc/{pid_str}/fdinfo"
                try:
                    fd_names = os.listdir(fdinfo_dir)
                except OSError:
                    continue
                for fd in fd_names:
                    try:
                        with open(f"{fdinfo_dir}/{fd}") as f:
                            if "drm-driver:" in f.read():
                                return True
                    except OSError:
                        continue
        except OSError:
            pass
        return False

    def poll(self) -> dict[int, dict]:
        # Mixed systems (e.g. NVIDIA + AMD) need both sources: nvidia-smi only sees NVIDIA cards.
        usage = self._poll_drm_fdinfo()
        if self._nvidia:
            for pid, stats in self._poll_nvidia().items():
                entry = usage.setdefault(pid, {"vram_mb": 0.0, "gpu_percent": 0.0})
                entry["vram_mb"] = entry.get("vram_mb", 0.0) + stats.get("vram_mb", 0.0)
                entry["gpu_percent"] = max(entry.get("gpu_percent", 0.0),
                                           stats.get("gpu_percent", 0.0))
        return usage

    def _poll_nvidia(self) -> dict[int, dict]:
        library = _nvml()
        if library is not None:
            return _slow_reading(("nvml-processes",), lambda: library.processes(
                list(range(library.device_count())))) or {}
        return self._poll_nvidia_smi()

    def _poll_nvidia_smi(self) -> dict[int, dict]:
        usage: dict[int, dict] = {}
        try:
            out = _nvidia_output([self._nvidia, "pmon", "-c", "1", "-s", "u"], timeout=3)
            for line in out.splitlines():
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                if len(parts) < 4:
                    continue
                try:
                    pid = int(parts[1])
                except ValueError:
                    continue
                sm = parts[3]
                # A process has one line per GPU it uses: the busiest one counts.
                entry = usage.setdefault(pid, {})
                entry["gpu_percent"] = max(
                    entry.get("gpu_percent", 0.0),
                    float(sm) if sm.replace(".", "", 1).isdigit() else 0.0,
                )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            pass

        try:
            out = _nvidia_output([self._nvidia, "--query-compute-apps=pid,used_memory",
                                  "--format=csv,noheader,nounits"], timeout=3)
            for line in out.splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) != 2:
                    continue
                try:
                    pid = int(parts[0])
                    vram_mb = float(parts[1])
                except ValueError:
                    continue
                entry = usage.setdefault(pid, {})
                entry["vram_mb"] = entry.get("vram_mb", 0.0) + vram_mb
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            pass
        return usage

    def _poll_drm_fdinfo(self) -> dict[int, dict]:
        if self._drm_reading is not None:
            now, fdinfo = self._drm_reading.read()
        else:
            now, fdinfo = time.monotonic(), _drm_fdinfo_by_pid()
        result: dict[int, dict] = {}

        for pid_str, entries in fdinfo:
            pid = int(pid_str)
            vram_kib = 0.0
            busy_ns = cycles = total_cycles = 0
            found_drm = False
            seen_clients: set[str] = set()  # dedupe fds pointing at the same DRM client
            for fd, content in entries:
                driver_match = _DRM_DRIVER_RE.search(content)
                if not driver_match:
                    continue
                # nvidia-smi already reports NVIDIA clients; counting them here too would double them.
                if self._nvidia and driver_match.group(1).startswith("nvidia"):
                    continue

                client_match = _DRM_CLIENT_ID_RE.search(content)
                client_id = client_match.group(1) if client_match else fd
                if client_id in seen_clients:
                    continue
                seen_clients.add(client_id)
                found_drm = True

                usage = _parse_drm_fdinfo(content)
                vram_kib += usage["vram_kib"] or 0
                for engine in _DRM_MAIN_ENGINES:
                    busy_ns += usage["ns"].get(engine, 0)
                    cycles += usage["cycles"].get(engine, 0)
                # The cycle total is the GPU clock, the same for every engine and client.
                total_cycles = max(total_cycles, *usage["total_cycles"].values(), 0)

            if not found_drm:
                continue

            gpu_percent = 0.0
            prev = self._prev_busy.get(pid)
            if prev is not None:
                prev_time, prev_busy, prev_cycles, prev_total = prev
                dt = now - prev_time
                if dt > 0:
                    gpu_percent = (busy_ns - prev_busy) / (dt * 1e9) * 100
                if total_cycles > prev_total:
                    gpu_percent = max(gpu_percent,
                                      (cycles - prev_cycles) / (total_cycles - prev_total) * 100)
                gpu_percent = max(0.0, min(100.0, gpu_percent))
            self._prev_busy[pid] = (now, busy_ns, cycles, total_cycles)
            result[pid] = {"vram_mb": vram_kib / 1024, "gpu_percent": gpu_percent}

        # Forget exited processes, or the dict keeps every PID that ever used the GPU.
        self._prev_busy = {pid: v for pid, v in self._prev_busy.items() if pid in result}
        return result


def _pci_location_text(address: str) -> str:
    """'0000:2d:00.0' -> 'PCI bus 45, device 0, function 0' (as Windows words it)."""
    match = re.search(r"([0-9a-fA-F]+):([0-9a-fA-F]+)\.([0-7])$", address.strip())
    if not match:
        return address
    bus, device, function = (int(part, 16) for part in match.groups())
    return f"PCI bus {bus}, device {device}, function {function}"


_GPU_VENDORS = {"Advanced Micro Devices": "AMD", "NVIDIA": "NVIDIA", "Intel": "Intel"}


def _lspci_gpu_name(slot: str) -> str | None:
    """Marketing name such as 'AMD Radeon RX 7900 XTX' from `lspci -mm`.

    lspci lists a device family ('Radeon RX 7900 XT/7900 XTX/7900 GRE/7900M');
    the board's subsystem name usually tells which variant it is.
    """
    try:
        out = subprocess.check_output(["lspci", "-mm", "-s", slot], text=True, timeout=2,
                                      stderr=subprocess.DEVNULL)
        fields = shlex.split(out.strip())
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError):
        return None
    positional = [f for f in fields if not f.startswith("-")]
    if len(positional) < 4:
        return None
    vendor_text, device_text = positional[2], positional[3]
    subsystem = positional[5] if len(positional) > 5 else ""
    vendor = next((short for key, short in _GPU_VENDORS.items() if key in vendor_text), "")
    bracket = re.search(r"\[([^\]]+)\]\s*$", device_text)
    family = bracket.group(1) if bracket else device_text
    variants = [v.strip() for v in family.split("/")]
    model = variants[0]
    if len(variants) > 1:
        # 'Radeon RX 7900 XT' + '7900 XTX' -> prefix 'Radeon RX', candidates per variant.
        tokens = variants[0].split()
        first_number = next((i for i, t in enumerate(tokens) if any(c.isdigit() for c in t)), 0)
        prefix = " ".join(tokens[:first_number])
        suffixes = [" ".join(tokens[first_number:]), *variants[1:]]
        matching = [v for v in suffixes if re.search(rf"\b{re.escape(v)}\b", subsystem)]
        if matching:
            model = f"{prefix} {max(matching, key=len)}".strip()
    return f"{vendor} {model}".strip()


# The system's list comes first, but old distributions ship one that lacks recent cards.
_AMDGPU_IDS_FILES = (
    "/usr/share/libdrm/amdgpu.ids",
    "/opt/amdgpu/share/libdrm/amdgpu.ids",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "amdgpu.ids"),
)


def _sysfs_hex(path: str) -> int | None:
    try:
        return int(_read_sysfs_str(path) or "", 16)
    except ValueError:
        return None


def _lookup_amdgpu_id(path: str, device: int, revision: int, subsystem: tuple) -> str | None:
    """Product name from a libdrm amdgpu.ids file, None if it does not list this card."""
    name = None
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                fields = [part.strip() for part in line.split(",", 2)]
                if line.startswith("#") or len(fields) != 3:
                    continue
                try:
                    ids = (int(fields[0], 16), int(fields[1], 16))
                except ValueError:
                    continue
                if line[0].isspace():  # board-specific override of the entry above
                    if name and ids == subsystem:
                        return fields[2]
                elif name:
                    return name
                elif ids == (device, revision):
                    name = fields[2]
    except (OSError, UnicodeDecodeError):
        return None
    return name


def _amdgpu_product_name(card_path: str) -> str | None:
    """Exact AMD model. One device ID can cover several cards (0x7590 is the RX 9050, RX 9060
    and RX 9060 XT), so only the ID together with the revision identifies the model.
    """
    if _sysfs_hex(f"{card_path}/vendor") != 0x1002:
        return None
    device = _sysfs_hex(f"{card_path}/device")
    revision = _sysfs_hex(f"{card_path}/revision")
    if device is None or revision is None:
        return None
    subsystem = (_sysfs_hex(f"{card_path}/subsystem_vendor"),
                 _sysfs_hex(f"{card_path}/subsystem_device"))
    for path in _AMDGPU_IDS_FILES:
        name = _lookup_amdgpu_id(path, device, revision, subsystem)
        if name:
            return name
    return None


RAPL_PERMISSION_HINT = N_("No read permission (Settings → Set up hardware data)")
_POWERCAP_BASE = "/sys/class/powercap"
# Newer Intel CPUs expose the same package counters via MSR, MMIO and TPMI; the
# MSR interface comes first so a package is not counted twice.
_RAPL_INTERFACES = ("intel-rapl", "intel-rapl-mmio", "intel-rapl-tpmi")


class _EnergyCounter:
    """Watts from a cumulative energy counter in µJ (RAPL energy_uj, hwmon energyN_input)."""

    def __init__(self, path: str, wrap_uj: int = 0):
        self.path = path
        self._wrap_uj = wrap_uj  # RAPL counters restart at max_energy_range_uj
        self._prev: tuple[float, int] | None = None
        self.permission_denied = False

    def poll_watts(self) -> float | None:
        """Average power since the previous call; None on the first call."""
        try:
            with open(self.path) as f:
                energy_uj = int(f.read().strip())
        except PermissionError:
            # RAPL energy_uj is root-only since Linux 5.10 (PLATYPUS side channel).
            self.permission_denied = True
            return None
        except (OSError, ValueError):
            return None
        self.permission_denied = False
        now = time.monotonic()
        prev, self._prev = self._prev, (now, energy_uj)
        if prev is None or now <= prev[0]:
            return None
        delta = energy_uj - prev[1]
        if delta < 0:  # the counter wrapped around
            if not self._wrap_uj:
                return None
            delta += self._wrap_uj
        return delta / 1_000_000 / (now - prev[0])


def _natural_key(text: str) -> list:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text)]


def _rapl_counters(kind: str, base: str = _POWERCAP_BASE) -> list[_EnergyCounter]:
    """One counter per socket for the RAPL zones named `kind` ("package", "uncore", …).

    Intel and AMD Zen both use the intel-rapl powercap interface. Top-level zones
    are package-N (or psys, the whole laptop platform on Skylake+, which is never
    added on top); sub-zones like intel-rapl:0:1 are core, uncore (Intel
    integrated graphics) and dram.
    """
    zones: dict[tuple[str | None, str], str] = {}
    for interface in _RAPL_INTERFACES:
        # Natural order, so socket 10 comes after socket 2 and counters line up with CPU 1, 2, …
        for zone_dir in sorted(glob.glob(f"{base}/{interface}:*"), key=_natural_key):
            name = _read_sysfs_str(f"{zone_dir}/name") or ""
            if not (name == kind or name.startswith(f"{kind}-")):
                continue
            if not os.path.exists(f"{zone_dir}/energy_uj"):
                continue
            package_dir = zone_dir.rsplit(":", 1)[0] if zone_dir.count(":") > 1 else zone_dir
            zones.setdefault((_read_sysfs_str(f"{package_dir}/name"), name), zone_dir)
    counters = []
    for zone_dir in zones.values():
        wrap = _read_sysfs_str(f"{zone_dir}/max_energy_range_uj") or ""
        counters.append(_EnergyCounter(f"{zone_dir}/energy_uj", int(wrap) if wrap.isdigit() else 0))
    return counters


def _nvidia_float(value: str) -> float | None:
    """nvidia-smi prints "[N/A]" / "[Not Supported]" for values old GeForce cards lack."""
    try:
        return float(value)
    except ValueError:
        return None


# Drivers that only keep the boot framebuffer alive: no GPU of their own.
_FRAMEBUFFER_DRIVERS = {"simple-framebuffer", "simpledrm", "efifb", "vesafb", "ofdrm"}


def _normalize_pci_slot(bus_id: str) -> str:
    """nvidia-smi prints "00000000:01:00.0", sysfs "0000:01:00.0"."""
    return bus_id.strip()[-12:].lower()


def _nvidia_gpu_slots() -> list[tuple[int, str, str | None]]:
    """(nvidia-smi index, PCI slot, driver version) for every GPU the NVIDIA driver drives,
    all from one call however many cards there are."""
    if not _NVIDIA_SMI:
        return []
    try:
        out = subprocess.check_output(
            [_NVIDIA_SMI, "--query-gpu=index,pci.bus_id,driver_version",
             "--format=csv,noheader"],
            text=True, timeout=5, stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return []
    gpus = []
    for line in out.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) >= 2 and parts[0].isdigit():
            version = parts[2] if len(parts) > 2 and parts[2] else None
            gpus.append((int(parts[0]), _normalize_pci_slot(parts[1]), version))
    return gpus


def list_gpus(drm_base: str = "/sys/class/drm") -> list[dict]:
    """Every GPU in the system, e.g. an NVIDIA and an AMD card side by side.

    NVIDIA cards with the proprietary driver are read through nvidia-smi, all others
    (amdgpu, i915, xe, nouveau, ...) through sysfs. The first entry is the GPU that
    used to be the only one shown: a dedicated card before the integrated one."""
    nvidia = _nvidia_gpu_slots()
    nvidia_by_slot = {slot: index for index, slot, _version in nvidia}
    cards = []
    try:
        names = sorted(os.listdir(drm_base), key=lambda name: (len(name), name))
    except OSError:
        names = []
    for name in names:
        if not re.match(r"^card\d+$", name):
            continue
        device = f"{drm_base}/{name}/device"
        try:
            with open(f"{device}/uevent") as f:
                uevent = f.read()
        except OSError:
            continue
        driver_match = re.search(r"DRIVER=(\S+)", uevent)
        driver = driver_match.group(1) if driver_match else ""
        if driver in _FRAMEBUFFER_DRIVERS:
            continue
        slot_match = re.search(r"PCI_SLOT_NAME=(\S+)", uevent)
        slot = slot_match.group(1).lower() if slot_match else None
        if slot is not None and slot in nvidia_by_slot:
            continue  # nvidia-smi reports this one
        if any(card["pci_slot"] == slot for card in cards if slot is not None):
            continue
        boot_vga = _read_sysfs_str(f"{device}/boot_vga") == "1"
        has_vram = os.path.exists(f"{device}/mem_info_vram_total")
        has_busy = os.path.exists(f"{device}/gpu_busy_percent")
        vendor = _read_sysfs_str(f"{device}/vendor") or ""
        score = (not boot_vga, has_vram, has_busy, vendor == "0x10de")
        cards.append({"backend": "sysfs", "index": None, "card_path": device,
                      "pci_slot": slot, "score": score})
    # Stable sort: equal cards keep the card0, card1, ... order.
    cards.sort(key=lambda card: card.pop("score"), reverse=True)
    for card in cards:
        # fdinfo of old kernels names no device: only usable when there is one card.
        card["only_drm_card"] = len(cards) == 1
    nvidia_gpus = [{"backend": "nvidia", "index": index, "card_path": None, "pci_slot": slot,
                    "driver_version": version}
                   for index, slot, version in sorted(nvidia, key=lambda gpu: gpu[0])]
    return nvidia_gpus + cards


# Fields of the per-round nvidia-smi query; older drivers lack the PCIe ones. The PCIe
# throughput is not a query field: it comes from dmon (rxpci/txpci).
_NVIDIA_FIELDS = ("name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,"
                  "pcie.link.gen.current,pcie.link.width.current,pcie.link.gen.max,"
                  "pcie.link.width.max")
_NVIDIA_LEGACY_FIELDS = "name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw"
# nvidia-smi dmon watches at most 16 GPUs per call.
_NVIDIA_DMON_MAX_GPUS = 16


def _parse_nvidia_row(fields: list[str]) -> dict:
    """One GPU's row of _NVIDIA_FIELDS or _NVIDIA_LEGACY_FIELDS (without engines)."""
    if len(fields) not in (6, 10):
        raise ValueError(f"unexpected nvidia-smi row: {fields}")
    name, util, mem_used, mem_total, temp, power = fields[:6]
    result = {
        "name": name,
        "percent": _nvidia_float(util) or 0.0,
        "vram_used_mb": _nvidia_float(mem_used),
        "vram_total_mb": _nvidia_float(mem_total),
        "temp_c": _nvidia_float(temp),
        "power_w": _nvidia_float(power),
    }
    if len(fields) == 10:
        result["pcie"] = _pcie_link_info(*fields[6:])
    else:
        # Keep older NVIDIA drivers usable when PCIe query fields are absent.
        result |= {"pcie": {}, "gtt_used_mb": None, "gtt_total_mb": None}
    return result


# dmon columns (-s ut) -> engine names; ofa (optical flow) has no graph of its own.
_NVIDIA_DMON_ENGINES = {"sm": "3D", "mem": "Memory Controller", "enc": "Video Encode",
                        "dec": "Video Decode", "jpg": "JPEG"}
_NVIDIA_DMON_PCIE = {"rxpci": "rx_mb_s", "txpci": "tx_mb_s"}


def _parse_nvidia_dmon(out: str) -> dict[int, dict]:
    """Per nvidia-smi index from `dmon -s ut` output: {"engines": {...}, "pcie": {rx/tx MB/s}}.
    Columns are found by the header, since older drivers print fewer of them."""
    columns = ["gpu", "sm", "mem", "enc", "dec"]
    samples = {}
    for line in out.splitlines():
        if line.startswith("#"):
            names = line.lstrip("#").split()
            if names and names[0] == "gpu":
                columns = names
            continue
        parts = line.split()
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        engines, pcie = {}, {}
        for name, part in zip(columns[1:], parts[1:]):
            try:
                value = float(part)
            except ValueError:  # "-" for what this GPU cannot report
                continue
            if name in _NVIDIA_DMON_ENGINES:
                engines[_NVIDIA_DMON_ENGINES[name]] = value
            elif name in _NVIDIA_DMON_PCIE:
                pcie[_NVIDIA_DMON_PCIE[name]] = value
        samples[int(parts[0])] = {"engines": engines, "pcie": pcie}
    return samples


def _with_nvidia_dmon(result: dict, sample: dict | None) -> dict:
    """result with the engine loads and PCIe throughput of one dmon sample."""
    sample = sample or {}
    result["engines"] = sample.get("engines", {})
    result["pcie"] = dict(result.get("pcie") or {}) | sample.get("pcie", {})
    return result


def _nvidia_query_all() -> dict[int, dict] | None:
    """_parse_nvidia_row for every NVIDIA GPU from one nvidia-smi call, None if it fails."""
    if not _NVIDIA_SMI:
        return None
    library = _nvml()
    if library is not None:
        rows = {index: row for index in range(library.device_count())
                if (row := _nvml_row(library, index)) is not None}
        if rows:
            return rows
    for fields in (_NVIDIA_FIELDS, _NVIDIA_LEGACY_FIELDS):
        try:
            out = subprocess.check_output(
                [_NVIDIA_SMI, f"--query-gpu=index,{fields}", "--format=csv,noheader,nounits"],
                text=True, timeout=5, stderr=subprocess.DEVNULL,
            )
            rows = {}
            for line in out.splitlines():
                parts = [part.strip() for part in line.split(",")]
                if parts and parts[0].isdigit():
                    rows[int(parts[0])] = _parse_nvidia_row(parts[1:])
            if rows:
                return rows
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError):
            continue
    return None


def _nvidia_engines_all(indices: list[int]) -> dict[int, dict] | None:
    """dmon sample (_parse_nvidia_dmon) of the given NVIDIA GPUs: from NVML, else one dmon
    call per 16 GPUs, which run side by side since each one samples for about a second."""
    if not _NVIDIA_SMI or not indices:
        return None
    library = _nvml()
    if library is not None:
        engines = {index: sample for index in indices
                   if (sample := library.engines(index)) is not None}
        if engines:
            return engines
    return _slow_reading(("dmon", *indices), lambda: _read_nvidia_engines(indices))


def _read_nvidia_engines(indices: list[int]) -> dict[int, dict] | None:
    chunks = [indices[start:start + _NVIDIA_DMON_MAX_GPUS]
              for start in range(0, len(indices), _NVIDIA_DMON_MAX_GPUS)]
    processes = []
    for chunk in chunks:
        try:
            processes.append(subprocess.Popen(
                [_NVIDIA_SMI, "dmon", "-c", "1", "-s", "ut",
                 "-i", ",".join(str(index) for index in chunk)],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            ))
        except OSError:
            continue
    engines = {}
    answered = False
    for process in processes:
        try:
            out, _ = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            continue
        if process.returncode == 0:
            answered = True
            engines |= _parse_nvidia_dmon(out)
    return engines if answered else None


# Memory-region queries of i915 and xe (include/uapi/drm/i915_drm.h, xe_drm.h). The
# render node allows them without root, unlike xe's tile*/physical_vram_size_bytes.
_DRM_IOCTL_I915_QUERY = 0xC0106479       # DRM_IOWR(0x40 + 0x39, struct drm_i915_query)
_DRM_IOCTL_XE_DEVICE_QUERY = 0xC0286440  # DRM_IOWR(0x40 + 0x00, struct drm_xe_device_query)
_I915_QUERY_MEMORY_REGIONS = 4
_XE_QUERY_MEM_REGIONS = 1
_I915_QUERY_ITEM = "=QiIQ"   # query_id, length, flags, data_ptr
_XE_DEVICE_QUERY = "=QIIQ2Q"  # extensions, query, size, data, reserved[2]
_DRM_MEM_REGION_SIZE = 88  # drm_i915_memory_region_info and drm_xe_mem_region
_DRM_MEMORY_CLASS_DEVICE = 1  # I915_MEMORY_CLASS_DEVICE / DRM_XE_MEM_REGION_CLASS_VRAM


def _sum_device_memory_regions(data: bytes, header_size: int) -> int | None:
    """Bytes of device memory (VRAM) in a memory-region query answer, None without any.

    Both drivers start the answer with a u32 region count; each 88-byte region starts
    with its u16 memory class and has its size as u64 at offset 8 (i915 probed_size,
    xe total_size)."""
    if len(data) < header_size:
        return None
    (count,) = struct.unpack_from("=I", data)
    total = None
    for index in range(count):
        offset = header_size + index * _DRM_MEM_REGION_SIZE
        if offset + _DRM_MEM_REGION_SIZE > len(data):
            break
        (mem_class,) = struct.unpack_from("=H", data, offset)
        (size,) = struct.unpack_from("=Q", data, offset + 8)
        if mem_class == _DRM_MEMORY_CLASS_DEVICE:
            total = (total or 0) + size
    return total


def _i915_query(fd: int, query_id: int) -> bytes | None:
    """One DRM_IOCTL_I915_QUERY item: asked once for its length, then for the data."""
    item = ctypes.create_string_buffer(struct.calcsize(_I915_QUERY_ITEM))
    struct.pack_into(_I915_QUERY_ITEM, item, 0, query_id, 0, 0, 0)
    request = bytearray(struct.pack("=IIQ", 1, 0, ctypes.addressof(item)))
    fcntl.ioctl(fd, _DRM_IOCTL_I915_QUERY, request)
    (length,) = struct.unpack_from("=i", item, 8)
    if length <= 0:  # negative: the error code of this item
        return None
    data = ctypes.create_string_buffer(length)
    struct.pack_into(_I915_QUERY_ITEM, item, 0, query_id, length, 0, ctypes.addressof(data))
    fcntl.ioctl(fd, _DRM_IOCTL_I915_QUERY, request)
    if struct.unpack_from("=i", item, 8)[0] <= 0:
        return None
    return data.raw


def _xe_device_query(fd: int, query: int) -> bytes | None:
    """One DRM_IOCTL_XE_DEVICE_QUERY: asked once for its size, then for the data."""
    request = bytearray(struct.pack(_XE_DEVICE_QUERY, 0, query, 0, 0, 0, 0))
    fcntl.ioctl(fd, _DRM_IOCTL_XE_DEVICE_QUERY, request)
    (size,) = struct.unpack_from("=I", request, 12)
    if size == 0:
        return None
    data = ctypes.create_string_buffer(size)
    struct.pack_into(_XE_DEVICE_QUERY, request, 0, 0, query, size, ctypes.addressof(data), 0, 0)
    fcntl.ioctl(fd, _DRM_IOCTL_XE_DEVICE_QUERY, request)
    return data.raw


def _drm_vram_total(card_path: str, driver: str) -> int | None:
    """VRAM size in bytes that i915 or xe report for this card, None for other drivers,
    integrated graphics or a render node the user may not open."""
    if driver not in ("i915", "xe"):
        return None
    nodes = sorted(glob.glob(f"{card_path}/drm/renderD*"))
    if not nodes:
        return None
    try:
        fd = os.open(f"/dev/dri/{os.path.basename(nodes[0])}", os.O_RDWR | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if driver == "xe":
            data = _xe_device_query(fd, _XE_QUERY_MEM_REGIONS)
            return _sum_device_memory_regions(data, 8) if data else None
        data = _i915_query(fd, _I915_QUERY_MEMORY_REGIONS)
        return _sum_device_memory_regions(data, 16) if data else None
    except OSError:
        return None
    finally:
        os.close(fd)


def _numbered_sensors(hwmon_dir: str, kind: str) -> list[str]:
    """hwmon `<kind>N_input` files ordered by N (temp2 before temp10)."""
    paths = glob.glob(f"{hwmon_dir}/{kind}[0-9]*_input")
    return sorted(paths, key=lambda path: int(re.search(r"(\d+)_input$", path).group(1)))


def _scan_drm_clients(fd_map: dict[str, list[str]] | None = None,
                      fdinfo: list | None = None) -> list[tuple[str | None, dict]]:
    """(drm-pdev or None, _parse_drm_fdinfo counters) of every DRM client of every process,
    deduped by client: a client opened through several fds is listed once. `fd_map`: see
    _drm_fdinfo_by_pid; `fdinfo`: a SharedDrmReading.read() to use instead of reading."""
    clients = []
    for _pid_str, entries in (fdinfo if fdinfo is not None else _drm_fdinfo_by_pid(fd_map)):
        seen_clients: set[tuple] = set()
        for fd, content in entries:
            key = _drm_client_key(content, fd)
            if key in seen_clients:
                continue
            seen_clients.add(key)
            clients.append((key[0], _parse_drm_fdinfo(content)))
    return clients


def _sum_drm_usage(clients: list[tuple[str | None, dict]], pci_slot: str | None = None,
                   only_drm_card: bool = True) -> dict:
    """Sum the fdinfo counters of one GPU's clients out of _scan_drm_clients().

    Clients of other GPUs are told apart by drm-pdev; those without it (old
    kernels) only count when this is the sole DRM card."""
    total = {"ns": {}, "cycles": {}, "total_cycles": {}, "capacity": {}, "vram_kib": None}
    for pdev, usage in clients:
        if pdev is not None:
            if pci_slot is not None and pdev != pci_slot:
                continue
        elif not only_drm_card:
            continue
        for key in ("ns", "cycles"):
            for engine, value in usage[key].items():
                total[key][engine] = total[key].get(engine, 0) + value
        # GPU clock and engine count are the same for every client: not summed.
        for key in ("total_cycles", "capacity"):
            for engine, value in usage[key].items():
                total[key][engine] = max(total[key].get(engine, 0), value)
        if usage["vram_kib"] is not None:
            total["vram_kib"] = (total["vram_kib"] or 0) + usage["vram_kib"]
    return total


def poll_gpus(monitors: list, drm_cache: DrmClientCache | None = None) -> list:
    """poll() of every monitor, with nvidia-smi and the /proc scan run once for all GPUs
    instead of once per GPU: with 20 cards a round takes about a second, not 20.
    With `drm_cache` the GPU clients are read from the fds it remembers."""
    nvidia_indices = [monitor._nvidia_index for monitor in monitors
                      if getattr(monitor, "_nvidia", None)
                      and getattr(monitor, "_nvidia_index", None) is not None]
    sysfs_count = sum(1 for monitor in monitors if getattr(monitor, "_card_path", None))
    shared: dict = {}
    if len(nvidia_indices) > 1:
        shared["nvidia_stats"] = _nvidia_query_all()
        if shared["nvidia_stats"] is not None:
            shared["nvidia_engines"] = _nvidia_engines_all(nvidia_indices) or {}
    if isinstance(drm_cache, SharedDrmReading):
        if sysfs_count:
            shared["drm_time"], fdinfo = drm_cache.read()
            shared["drm_clients"] = _scan_drm_clients(fdinfo=fdinfo)
    elif sysfs_count > 1 or (sysfs_count and drm_cache is not None):
        shared["drm_clients"] = _scan_drm_clients(drm_cache.fd_map() if drm_cache else None)
    snapshots = []
    for monitor in monitors:
        if getattr(monitor, "_nvidia", None):
            kwargs = {key: shared[key] for key in ("nvidia_stats", "nvidia_engines")
                      if key in shared}
        elif getattr(monitor, "_card_path", None):
            kwargs = {key: shared[key] for key in ("drm_clients", "drm_time") if key in shared}
        else:
            kwargs = {}
        snapshots.append(monitor.poll(**kwargs))
    return snapshots


class GpuSystemMonitor:
    """Best-effort overall (not per-process) GPU stats for one GPU: utilization/VRAM/temp/power.

    Uses `nvidia-smi` for NVIDIA cards with the proprietary driver, else the
    AMD/Intel/nouveau sysfs interface under /sys/class/drm/cardN/device
    (gpu_busy_percent, mem_info_vram_*, hwmon temp/power). Without `gpu` (an entry
    of list_gpus()) it watches the first GPU.
    """

    def __init__(self, gpu: dict | None = None):
        if gpu is None:
            gpus = list_gpus()
            gpu = gpus[0] if gpus else {}
        self._nvidia = _NVIDIA_SMI if gpu.get("backend") == "nvidia" else None
        self._nvidia_index = gpu.get("index")
        self._card_path = gpu.get("card_path") if gpu.get("backend") == "sysfs" else None
        self._pci_slot = gpu.get("pci_slot")
        self._driver_version = gpu.get("driver_version")
        self._only_drm_card = gpu.get("only_drm_card", True)
        self._power_counter = self._find_power_counter() if self._card_path else None
        self._prev_engine_usage: dict | None = None
        self._prev_engine_time: float | None = None
        self._queried_vram_total: int | None = None
        self._vram_total_queried = False
        # Name / driver / PCI location never change, so they are read only once.
        self._static_info = (self._nvidia_static_info() if self._nvidia
                             else self._sysfs_static_info() if self._card_path else {})

    def available(self) -> bool:
        return bool(self._nvidia or self._card_path)

    def _nvidia_command(self, *args: str) -> list[str]:
        """nvidia-smi call limited to this GPU (without -i it reports all of them)."""
        selector = ["-i", str(self._nvidia_index)] if self._nvidia_index is not None else []
        return [self._nvidia, *args, *selector]

    def _find_power_counter(self) -> _EnergyCounter | None:
        """Energy counter for GPUs without a power sensor: Intel Arc (i915/xe hwmon
        energy1_input; xe may only have energy2_input, the package) or Intel
        integrated graphics (RAPL uncore zone)."""
        for hwmon_dir in sorted(glob.glob(f"{self._card_path}/hwmon/hwmon*")):
            for energy_path in _numbered_sensors(hwmon_dir, "energy"):
                return _EnergyCounter(energy_path)
        is_intel_igpu = (_read_sysfs_str(f"{self._card_path}/vendor") == "0x8086"
                         and os.path.basename(os.path.realpath(self._card_path)) == "0000:00:02.0")
        uncore = _rapl_counters("uncore") if is_intel_igpu else []
        return uncore[0] if len(uncore) == 1 else None

    def poll(self, nvidia_stats: dict | None = None, nvidia_engines: dict | None = None,
             drm_clients: list | None = None, drm_time: float | None = None) -> dict | None:
        """Current stats; poll_gpus() hands in what it already read for all GPUs at once
        (_nvidia_query_all, _nvidia_engines_all, _scan_drm_clients)."""
        if self._nvidia:
            stats = (nvidia_stats or {}).get(self._nvidia_index)
            if stats is not None:
                result = _with_nvidia_dmon(dict(stats),
                                           nvidia_engines.get(self._nvidia_index)
                                           if nvidia_engines is not None
                                           else self._poll_nvidia_dmon())
            else:
                result = self._poll_nvidia()
        elif self._card_path:
            result = self._poll_sysfs()
            if result is not None:
                usage = (self._collect_drm_usage(self._pci_slot, self._only_drm_card)
                         if drm_clients is None
                         else _sum_drm_usage(drm_clients, self._pci_slot, self._only_drm_card))
                result["engines"] = self._poll_sysfs_engines(usage, drm_time)
                if result["vram_used_mb"] is None and usage["vram_kib"] is not None:
                    # Intel Arc has no mem_info_vram_used: add up what its clients hold.
                    result["vram_used_mb"] = usage["vram_kib"] / 1024
                if result["percent"] is None:
                    # i915/xe/nouveau have no gpu_busy_percent: use the busiest engine.
                    result["percent"] = min(100.0, max(result["engines"].values(), default=0.0))
        else:
            return None
        return (result | self._static_info) if result is not None else None

    def _nvidia_static_info(self) -> dict:
        if self._driver_version and self._pci_slot:
            # list_gpus() already read both: no nvidia-smi call per GPU at start.
            return {"driver": "nvidia", "driver_version": self._driver_version,
                    "pci_location": _pci_location_text(self._pci_slot)}
        try:
            out = subprocess.check_output(
                self._nvidia_command("--query-gpu=driver_version,pci.bus_id",
                                     "--format=csv,noheader"),
                text=True, timeout=2, stderr=subprocess.DEVNULL,
            )
            version, bus_id = (part.strip() for part in out.splitlines()[0].split(","))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError,
                IndexError, ValueError):
            return {}
        return {"driver": "nvidia", "driver_version": version,
                "pci_location": _pci_location_text(bus_id)}

    def _sysfs_static_info(self) -> dict:
        try:
            with open(f"{self._card_path}/uevent") as f:
                uevent = f.read()
        except OSError:
            return {}
        driver = re.search(r"DRIVER=(\w+)", uevent)
        slot = re.search(r"PCI_SLOT_NAME=(\S+)", uevent)
        driver_name = driver.group(1) if driver else ""
        info = {"driver": driver_name}
        version = _read_sysfs_str(f"/sys/module/{driver_name}/version") if driver_name else None
        # In-tree drivers (amdgpu, i915, nouveau) have no own version: they ship with the kernel.
        info["driver_version"] = version or f"Kernel {platform.release()}"
        if slot:
            info["pci_location"] = _pci_location_text(slot.group(1))
        name = _amdgpu_product_name(self._card_path) or (slot and _lspci_gpu_name(slot.group(1)))
        if name:
            info["name"] = name
        return info

    def _poll_nvidia(self) -> dict | None:
        library = _nvml()
        if library is not None and self._nvidia_index is not None:
            result = _nvml_row(library, self._nvidia_index)
            if result is not None:
                return _with_nvidia_dmon(result, self._poll_nvidia_dmon())
        # Older drivers lack the PCIe fields: they get the legacy query.
        for fields in (_NVIDIA_FIELDS, _NVIDIA_LEGACY_FIELDS):
            try:
                out = subprocess.check_output(
                    self._nvidia_command(f"--query-gpu={fields}", "--format=csv,noheader,nounits"),
                    text=True, timeout=2, stderr=subprocess.DEVNULL,
                )
                result = _parse_nvidia_row([part.strip() for part in out.splitlines()[0].split(",")])
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError,
                    IndexError, ValueError):
                continue
            return _with_nvidia_dmon(result, self._poll_nvidia_dmon())
        return None

    def _poll_nvidia_dmon(self) -> dict:
        library = _nvml()
        if library is not None and self._nvidia_index is not None:
            sample = library.engines(self._nvidia_index)
            if sample is not None:
                return sample
        try:
            out = _nvidia_output(self._nvidia_command("dmon", "-c", "1", "-s", "ut"), timeout=2)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            return {}
        return next(iter(_parse_nvidia_dmon(out).values()), {})

    def _poll_sysfs_engines(self, usage: dict, now: float | None = None) -> dict[str, float]:
        """`now`: when `usage` was read, if not just now (a shared reading)."""
        now = time.monotonic() if now is None else now
        prev = self._prev_engine_usage
        engines: dict[str, float] = {}
        if prev is not None and self._prev_engine_time is not None:
            dt = now - self._prev_engine_time
            percents: dict[str, float] = {}
            if dt > 0:
                for engine, ns in usage["ns"].items():
                    delta = ns - prev["ns"].get(engine, ns)
                    if delta >= 0:
                        percents[engine] = delta / (dt * 1e9) * 100
            for engine, cycles in usage["cycles"].items():
                # xe: busy cycles over elapsed GPU cycles.
                delta = cycles - prev["cycles"].get(engine, cycles)
                elapsed = (usage["total_cycles"].get(engine, 0)
                           - prev["total_cycles"].get(engine, 0))
                if delta >= 0 and elapsed > 0:
                    percents[engine] = delta / elapsed * 100
            for engine, percent in percents.items():
                # i915/xe add up all engines of a class (e.g. two video engines).
                percent /= max(1, usage["capacity"].get(engine, 1))
                label = _GPU_ENGINE_LABELS.get(engine, engine)
                engines[label] = engines.get(label, 0.0) + max(0.0, min(100.0, percent))
        self._prev_engine_usage = usage
        self._prev_engine_time = now
        return engines

    @staticmethod
    def _collect_drm_usage(pci_slot: str | None = None, only_drm_card: bool = True) -> dict:
        """Sum the fdinfo counters (see _parse_drm_fdinfo) of one GPU across all
        processes, deduped by DRM client."""
        return _sum_drm_usage(_scan_drm_clients(), pci_slot, only_drm_card)

    def _query_vram_total(self) -> int | None:
        """VRAM size from the i915/xe driver itself; asked only once since it never changes
        (the query may wake a sleeping card)."""
        if not self._vram_total_queried:
            self._vram_total_queried = True
            self._queried_vram_total = _drm_vram_total(self._card_path,
                                                       self._static_info.get("driver", ""))
        return self._queried_vram_total

    def _poll_sysfs(self) -> dict | None:
        percent = self._read_float(f"{self._card_path}/gpu_busy_percent")
        vram_used = self._read_float(f"{self._card_path}/mem_info_vram_used")
        vram_total = self._read_float(f"{self._card_path}/mem_info_vram_total")
        if vram_total is None:
            # xe (Intel Arc): per tile; often readable by root only.
            tiles = [self._read_float(path) for path in
                     sorted(glob.glob(f"{self._card_path}/tile*/physical_vram_size_bytes"))]
            vram_total = sum(tiles) if tiles and None not in tiles else None
        if vram_total is None:
            vram_total = self._query_vram_total()
        gtt_used = self._read_float(f"{self._card_path}/mem_info_gtt_used")
        gtt_total = self._read_float(f"{self._card_path}/mem_info_gtt_total")
        temp_c = power_w = None
        hwmon_base = f"{self._card_path}/hwmon"
        try:
            hwmon_dirs = os.listdir(hwmon_base)
        except OSError:
            hwmon_dirs = []
        for hwmon in hwmon_dirs:
            hwmon_dir = f"{hwmon_base}/{hwmon}"
            # amdgpu/nouveau: temp1 (edge); xe: temp2 (package) / temp3 (VRAM).
            for temp_path in _numbered_sensors(hwmon_dir, "temp"):
                temp_c = self._read_float(temp_path)
                if temp_c is not None:
                    temp_c /= 1000
                    break
            power_raw = (self._read_float(f"{hwmon_dir}/power1_average")
                         or self._read_float(f"{hwmon_dir}/power1_input"))
            power_w = power_raw / 1_000_000 if power_raw is not None else None
            break
        power_reason = None
        if power_w is None and self._power_counter is not None:
            power_w = self._power_counter.poll_watts()
            if self._power_counter.permission_denied:
                power_reason = RAPL_PERMISSION_HINT
        return {
            "name": self._read_name(),
            "percent": percent,
            "power_reason": power_reason,
            "vram_used_mb": (vram_used / (1024 * 1024)) if vram_used is not None else None,
            "vram_total_mb": (vram_total / (1024 * 1024)) if vram_total is not None else None,
            "gtt_used_mb": (gtt_used / (1024 * 1024)) if gtt_used is not None else None,
            "gtt_total_mb": (gtt_total / (1024 * 1024)) if gtt_total is not None else None,
            "temp_c": temp_c,
            "power_w": power_w,
            "pcie": _pcie_link_info(
                _read_sysfs_str(f"{self._card_path}/current_link_speed") or "",
                _read_sysfs_str(f"{self._card_path}/current_link_width") or "",
                _read_sysfs_str(f"{self._card_path}/max_link_speed") or "",
                _read_sysfs_str(f"{self._card_path}/max_link_width") or "",
            ),
        }

    @staticmethod
    def _read_float(path: str) -> float | None:
        try:
            with open(path) as f:
                return float(f.read().strip())
        except (OSError, ValueError):
            return None

    def _read_name(self) -> str:
        try:
            with open(f"{self._card_path}/uevent") as f:
                match = re.search(r"DRIVER=(\w+)", f.read())
            if match:
                return f"GPU ({match.group(1)})"
        except OSError:
            pass
        return "GPU"


class WorkerStopped(subprocess.SubprocessError):
    """Raised by StoppableWorker._run_command once stop() has been requested."""


def _run_capture(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)


class StoppableWorker(QThread):
    """QThread whose stop() never uses terminate().

    Cancelling a thread that runs Python code can leave the GIL or allocator locks
    held (that crashed the app on close). Instead run() checks `_stop_event`, and
    stop() ends the external command the thread is waiting on (see _run_command)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._stop_event = threading.Event()
        self._child_lock = threading.Lock()
        self._child: subprocess.Popen | None = None
        # set_paused(): a worker whose tab is hidden skips its rounds (see _wait_turn).
        self._paused = threading.Event()
        self._wake = threading.Event()

    def set_paused(self, paused: bool) -> None:
        """Paused while nobody sees the rows; resuming starts the next round at once."""
        if paused:
            self._paused.set()
        elif self._paused.is_set():
            self._paused.clear()
            self._wake.set()

    def is_paused(self) -> bool:
        return self._paused.is_set()

    def _wait_turn(self, seconds: float) -> bool:
        """Waits `seconds`, or less once set_paused(False) or stop() is called.
        True when the worker is to stop."""
        self._wake.wait(seconds)
        self._wake.clear()
        return self._stop_event.is_set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake.set()
        # SIGTERM first: sudo forwards it to its root child, SIGKILL would orphan it.
        self._signal_child(kill=False)
        if not self.wait(3000):
            self._signal_child(kill=True)
            self.wait()

    def _signal_child(self, kill: bool) -> None:
        with self._child_lock:
            if self._child is None:
                return
            try:
                if kill:
                    self._child.kill()
                else:
                    self._child.terminate()
            except OSError:
                pass

    def _run_command(self, cmd: list[str], timeout: float, *, stderr=subprocess.PIPE,
                     check: bool = False) -> subprocess.CompletedProcess:
        """subprocess.run() that stop() can interrupt; raises WorkerStopped then.

        Also works on a worker that was never started (the remote server uses that)."""
        with self._child_lock:
            if self._stop_event.is_set():
                raise WorkerStopped(cmd)
            child = self._child = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr,
                text=True, encoding="utf-8", errors="replace",
            )
        try:
            try:
                stdout, error_output = child.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                raise
        finally:
            with self._child_lock:
                self._child = None
        if self._stop_event.is_set():
            raise WorkerStopped(cmd)
        if check and child.returncode:
            raise subprocess.CalledProcessError(child.returncode, cmd, stdout, error_output)
        return subprocess.CompletedProcess(cmd, child.returncode, stdout, error_output)


class GpuSystemWorker(StoppableWorker):
    """Poll overall statistics of every GPU without blocking the Qt UI thread."""

    snapshotReady = Signal(object)

    def __init__(self, interval: float = 0.5, parent=None):
        super().__init__(parent)
        self._interval = interval
        self._monitors = [GpuSystemMonitor(gpu) for gpu in list_gpus()]
        self._drm_cache = shared_drm_reading()

    @property
    def gpu_count(self) -> int:
        return len(self._monitors)

    def run(self) -> None:
        while not self._stop_event.is_set():
            # One entry per GPU (None while a GPU cannot be read), in list_gpus() order.
            snapshots = poll_gpus(self._monitors, self._drm_cache)
            if self._stop_event.is_set():
                return
            self.snapshotReady.emit(snapshots)
            self._stop_event.wait(self._interval)


class CpuPowerMonitor:
    """Best-effort CPU package power draw via Linux RAPL (/sys/class/powercap).

    Works on Intel (Sandy Bridge and newer) and AMD Zen, on every distro, as long
    as energy_uj is readable (root-only since Linux 5.10, see hardware_setup).
    The zenpower hwmon driver is only a fallback, so nothing is counted twice.
    Returns None when unavailable so the UI can show a reason instead of 0.
    """

    def __init__(self):
        self._counters = _rapl_counters("package")
        # Intel's core sub-zone (PP0) is all cores together. On AMD the kernel reads the
        # per-core energy register of a single core there, so it is no total at all.
        self._core_counters = [] if _is_amd_cpu() else _rapl_counters("core")
        self._hwmon_power_paths = [] if self._counters else self._find_hwmon_power_paths()
        self.cpu_watts: list[float | None] = []
        self.cores_watts: float | None = None

    def available(self) -> bool:
        return bool(self._counters or self._hwmon_power_paths)

    def unavailable_reason(self) -> str:
        if any(counter.permission_denied for counter in self._counters):
            return RAPL_PERMISSION_HINT
        if self.available():
            return N_("Measuring …")  # RAPL needs two samples for a rate
        return N_("The kernel provides no CPU power sensor")

    @staticmethod
    def _find_hwmon_power_paths() -> list[str]:
        paths = []
        for hwmon_dir in sorted(glob.glob("/sys/class/hwmon/hwmon*"), key=_natural_key):
            name = _read_sysfs_str(f"{hwmon_dir}/name")
            if name not in ("zenpower", "zenpower3"):
                continue
            for filename in ("power1_average", "power1_input"):
                path = f"{hwmon_dir}/{filename}"
                if os.path.exists(path):
                    paths.append(path)
                    break
        return paths

    def poll_watts(self) -> float | None:
        """Sum over all sockets; the per-socket values land in cpu_watts."""
        # Poll every counter, so each one keeps its previous sample up to date.
        readings = [counter.poll_watts() for counter in self._counters]
        if not self._counters:
            readings = [self._read_hwmon_watts(path) for path in self._hwmon_power_paths]
        # One entry per socket (CPU 1, CPU 2, …), None while one cannot be read.
        self.cpu_watts = readings
        core_readings = [counter.poll_watts() for counter in self._core_counters]
        self.cores_watts = (sum(core_readings)
                            if core_readings and None not in core_readings else None)
        watts = [value for value in readings if value is not None]
        return sum(watts) if watts else None

    @staticmethod
    def _read_hwmon_watts(path: str) -> float | None:
        try:
            with open(path) as f:
                return int(f.read().strip()) / 1_000_000
        except (OSError, ValueError):
            return None


def _is_amd_cpu(cpuinfo_path: str = "/proc/cpuinfo") -> bool:
    try:
        with open(cpuinfo_path) as f:
            for line in f:
                if line.startswith("vendor_id"):
                    return "AuthenticAMD" in line or "HygonGenuine" in line
    except OSError:
        pass
    return False


def get_cpu_model_name() -> str:
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return N_("Unknown CPU")


# Chips that measure something else than the CPU, even when a label says "CPU".
_NON_CPU_SENSOR_CHIPS = {"nvme", "drivetemp", "amdgpu", "radeon", "nouveau", "i915", "xe",
                         "jc42", "spd5118", "iwlwifi_1", "mt7921_phy0", "BAT0", "BAT1",
                         "acpitz", "pch_cannonlake", "pch_skylake"}


def get_cpu_temperatures() -> list[float]:
    """One temperature per CPU socket (CPU 1, CPU 2, …); a single value on ordinary PCs.

    psutil merges chips of the same name: two Intel sockets show up as one "coretemp"
    list with "Package id 0" and "Package id 1", two AMD sockets as one "k10temp" list
    with a "Tctl" from each chip.
    """
    try:
        temps = psutil.sensors_temperatures()
    except (AttributeError, OSError):
        return []
    for key in ("k10temp", "coretemp", "zenpower", "cpu_thermal", "acpitz"):
        entries = temps.get(key)
        if not entries:
            continue
        packages = sorted(
            (int(match.group(1)), entry.current) for entry in entries
            if (match := re.fullmatch(r"Package id (\d+)", entry.label or ""))
        )
        if packages:
            return [current for _package, current in packages]
        # Zen 1 chips report both: Tdie is the real one, Tctl carries a fan offset.
        for label in ("Tdie", "Tctl"):
            per_chip = [entry.current for entry in entries if entry.label == label]
            if per_chip:
                return per_chip
        return [entries[0].current]
    # Without a CPU driver only a board chip may still see the CPU: AMD SB-TSI or
    # Intel PECI first, then the socket thermistor. Never an NVMe or GPU sensor.
    for pattern in (r"\b(TSI|PECI)\b", r"\bCPU"):
        for name, entries in temps.items():
            if name in _NON_CPU_SENSOR_CHIPS:
                continue
            for entry in entries:
                if re.search(pattern, entry.label or "", re.IGNORECASE):
                    return [entry.current]
    return []


def get_cpu_temperature() -> float | None:
    """The hottest CPU socket, as that is the one that throttles first."""
    return max(get_cpu_temperatures(), default=None)


@functools.lru_cache(maxsize=1)
def get_cpu_socket_count(cpu_base: str = "/sys/devices/system/cpu") -> int:
    """Number of physical CPUs (sockets); 1 when the kernel doesn't say."""
    packages = {
        _read_sysfs_str(path)
        for path in glob.glob(f"{cpu_base}/cpu[0-9]*/topology/physical_package_id")
    }
    packages.discard(None)
    return max(len(packages), 1)


_HWMON_BASE = "/sys/class/hwmon"


def get_ccd_temperatures(hwmon_base: str = _HWMON_BASE) -> list[float]:
    """One temperature per CCD (the core chiplets of Ryzen, Threadripper and EPYC).

    k10temp labels them Tccd1 … Tccd12 per chip. sysfs is read directly because
    psutil sorts temp10 before temp3 and merges the chips of several sockets.
    """
    temps = []
    for hwmon_dir in sorted(glob.glob(f"{hwmon_base}/hwmon*"), key=_natural_key):
        if _read_sysfs_str(f"{hwmon_dir}/name") != "k10temp":
            continue
        per_chip = []
        for label_path in glob.glob(f"{hwmon_dir}/temp*_label"):
            match = re.fullmatch(r"Tccd(\d+)", _read_sysfs_str(label_path) or "")
            value = _read_sysfs_str(label_path.removesuffix("_label") + "_input")
            if match and value and value.lstrip("-").isdigit():
                per_chip.append((int(match.group(1)), int(value) / 1000))
        temps.extend(temp for _ccd, temp in sorted(per_chip))
    return temps


def _parse_cpu_list(text: str) -> list[int]:
    """"0-7,16-23" -> [0, …, 7, 16, …, 23]."""
    cpus = []
    for part in text.split(","):
        first, _, last = part.partition("-")
        if first.isdigit() and (not last or last.isdigit()):
            cpus.extend(range(int(first), int(last or first) + 1))
    return cpus


@functools.lru_cache(maxsize=1)
def get_l3_cpu_groups(cpu_base: str = "/sys/devices/system/cpu") -> tuple[tuple[int, ...], ...]:
    """The logical CPUs sharing each L3 cache, ordered by their first CPU.

    On AMD Zen 3 and newer one L3 is one CCD; Zen 2 has two (one per CCX).
    """
    groups = set()
    for path in glob.glob(f"{cpu_base}/cpu[0-9]*/cache/index*/level"):
        if _read_sysfs_str(path) != "3":
            continue
        cpus = _parse_cpu_list(_read_sysfs_str(path.removesuffix("level") + "shared_cpu_list") or "")
        if cpus:
            groups.add(tuple(cpus))
    return tuple(sorted(groups))


def get_ccd_cpu_groups(ccd_count: int, l3_groups=None) -> list[list[int]]:
    """The logical CPUs of each CCD, or [] when they can't be matched to the CCDs.

    Zen 2 has two L3 caches per CCD, so consecutive groups are merged until there is
    one per CCD.
    """
    if l3_groups is None:
        l3_groups = get_l3_cpu_groups()
    if not ccd_count or not l3_groups or len(l3_groups) % ccd_count:
        return []
    per_ccd = len(l3_groups) // ccd_count
    return [sorted(cpu for group in l3_groups[index:index + per_ccd] for cpu in group)
            for index in range(0, len(l3_groups), per_ccd)]


def parse_energy_sample(line: str) -> tuple[int, int, dict[int, int]] | None:
    """One line of the helper's cpu-energy stream: "<monotonic ns> <energy unit> <cpu>:<raw> …"."""
    words = line.split()
    if len(words) < 3 or not words[0].isdigit() or not words[1].isdigit():
        return None
    counters = {}
    for word in words[2:]:
        cpu, _, raw = word.partition(":")
        if not cpu.isdigit() or not raw.isdigit():
            return None
        counters[int(cpu)] = int(raw)
    return int(words[0]), int(words[1]), counters


def energy_watts(previous: tuple[int, int, dict[int, int]],
                 current: tuple[int, int, dict[int, int]]) -> dict[int, float]:
    """Watts of each CPU between two samples. The counters are 32 bits wide and wrap."""
    elapsed = (current[0] - previous[0]) / 1e9
    if elapsed <= 0 or current[1] != previous[1]:
        return {}
    joules_per_count = 2.0 ** -current[1]
    return {cpu: ((raw - previous[2][cpu]) & 0xFFFFFFFF) * joules_per_count / elapsed
            for cpu, raw in current[2].items() if cpu in previous[2]}


class CcdPowerMonitor:
    """Power draw of each CCD of an AMD CPU, from the energy register of every core.

    Those registers need root, so this only runs once the hardware data setup in the
    settings is done. The helper then streams a sample a second through one sudo call,
    so the system log gets one line per start instead of one a second. Without the
    setup ccd_watts() returns [] and nothing is shown.
    """

    CHECK_SECONDS = 30

    def __init__(self, cpu_base: str = "/sys/devices/system/cpu"):
        self._cpu_base = cpu_base
        self._amd = _is_amd_cpu()
        self._lock = threading.Lock()
        self._watts: dict[int, float] = {}
        self._process: subprocess.Popen | None = None
        self._started_helper: tuple | None = None
        self._failed_helper: tuple | None = None
        self._next_check = 0.0
        self._stopped = False
        self._core_cpus: dict[int, bool] = {}
        self._online: str | None = None

    @staticmethod
    def _helper_identity(helper: str) -> tuple | None:
        try:
            info = os.stat(helper)
        except OSError:
            return None
        return helper, info.st_ino, info.st_mtime_ns

    def _ensure_running(self) -> None:
        if self._stopped or not self._amd:
            return
        online = _read_sysfs_str(f"{self._cpu_base}/online")
        if online != self._online:
            # CPUs were switched off or on. The helper reads the CPUs it found at its start:
            # it ends when one of them goes away and never sees one that comes back.
            self._online = online
            self._core_cpus.clear()
            self._next_check = 0.0
            self._end_process()
        if self._process is not None:
            if self._process.poll() is None:
                return
            # An older helper doesn't know cpu-energy, or the CPU has no such register.
            # Try again only once the setup has installed a different helper.
            self._failed_helper = self._started_helper
            self._process = None
        now = time.monotonic()
        if now < self._next_check:
            return
        self._next_check = now + self.CHECK_SECONDS
        helper = sudo_helper()
        identity = self._helper_identity(helper) if helper else None
        if identity is None or identity == self._failed_helper:
            return
        try:
            process = subprocess.Popen(
                ["sudo", "-n", helper, "cpu-energy"], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            )
        except OSError:
            self._failed_helper = identity
            return
        self._process = process
        self._started_helper = identity
        threading.Thread(target=self._read_stream, args=(process,), daemon=True).start()

    def _read_stream(self, process: subprocess.Popen) -> None:
        previous = None
        try:
            for line in process.stdout:
                if self._process not in (None, process):
                    return  # replaced; closing the pipe ends the helper if nothing else did
                sample = parse_energy_sample(line)
                if sample is None:
                    continue
                if previous is not None:
                    watts = energy_watts(previous, sample)
                    with self._lock:
                        self._watts = watts
                previous = sample
        except (OSError, ValueError):
            pass
        finally:
            process.stdout.close()
        with self._lock:
            if self._process in (None, process):
                self._watts = {}

    def _is_first_thread(self, cpu: int) -> bool:
        """Both threads of a core read the same register; only the first one counts."""
        if cpu not in self._core_cpus:
            siblings = _parse_cpu_list(_read_sysfs_str(
                f"{self._cpu_base}/cpu{cpu}/topology/thread_siblings_list") or "")
            self._core_cpus[cpu] = not siblings or min(siblings) == cpu
        return self._core_cpus[cpu]

    def ccd_watts(self, groups: list[list[int]]) -> list[float | None]:
        """Watts per CCD, in the order of `groups`; [] while nothing can be measured."""
        self._ensure_running()
        with self._lock:
            watts = dict(self._watts)
        if not watts or not groups:
            return []
        result = []
        for cpus in groups:
            cores = [cpu for cpu in cpus if self._is_first_thread(cpu)]
            values = [watts.get(cpu) for cpu in cores]
            result.append(sum(values) if values and None not in values else None)
        return result

    def stop(self) -> None:
        self._stopped = True
        process = self._end_process()
        if process is None:
            return
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass

    def _end_process(self) -> subprocess.Popen | None:
        process, self._process = self._process, None
        if process is not None:
            # The helper runs as root, so only sudo, which forwards the signal, can end it.
            try:
                process.terminate()
            except OSError:
                pass
        return process


def read_dmi_memory() -> str | None:
    """Output of "dmidecode -t memory" via the restricted hardware helper when available."""
    commands = []
    helper = sudo_helper()
    if helper:
        commands.append(["sudo", "-n", helper, "memory"])
    dmidecode = shutil.which("dmidecode")
    if dmidecode:
        commands.append([dmidecode, "-t", "memory"])
    for command in commands:
        try:
            return subprocess.check_output(
                command, text=True, timeout=2, stderr=subprocess.DEVNULL,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            continue
    return None


def ram_speed_from_dmi(text: str | None) -> int | None:
    """Configured DIMM speed in MT/s from "dmidecode -t memory" output."""
    if not text:
        return None
    configured_speeds = []
    reported_speeds = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Configured Memory Speed:"):
            match = re.search(r"(\d+)\s*(MT/s|MHz)", line)
            if match:
                configured_speeds.append(int(match.group(1)))
        elif line.startswith("Speed:"):
            match = re.search(r"(\d+)\s*(MT/s|MHz)", line)
            if match:
                reported_speeds.append(int(match.group(1)))
    speeds = configured_speeds or reported_speeds
    return max(speeds) if speeds else None


def get_ram_speed_mhz() -> int | None:
    """Configured DIMM speed via the restricted hardware helper when available."""
    return ram_speed_from_dmi(read_dmi_memory())


def _is_ram_chip(chip: str) -> bool:
    """Sensor chips that sit on the memory modules."""
    return chip.lower().startswith(("jc42", "spd"))


def get_ram_temperature() -> tuple[float | None, int]:
    """Return average temperature and detected DIMM sensor count (JC42/SPD)."""
    try:
        temperatures = psutil.sensors_temperatures()
    except (AttributeError, OSError):
        return None, 0
    values = [
        entry.current
        for chip, entries in temperatures.items()
        if _is_ram_chip(chip)
        for entry in entries
        if entry.current is not None
    ]
    return (sum(values) / len(values), len(values)) if values else (None, 0)


def _read_sysfs_str(path: str) -> str | None:
    try:
        with open(path) as f:
            value = f.read().strip()
        return value or None
    except OSError:
        return None


def _read_disk_temp_c(dev_path: str) -> float | None:
    for hwmon_base in (f"{dev_path}/device/hwmon", f"{dev_path}/device/device/hwmon"):
        try:
            hwmon_dirs = os.listdir(hwmon_base)
        except OSError:
            continue
        for hwmon in hwmon_dirs:
            try:
                with open(f"{hwmon_base}/{hwmon}/temp1_input") as f:
                    return int(f.read().strip()) / 1000
            except (OSError, ValueError):
                continue
    return None


def _smartctl_disk_stats(device: str, use_sudo: bool = False, run=None) -> dict:
    """Return the best-effort SMART reading of one Linux block device: lifetime totals,
    health, sector counts and the attribute list (see app.smart_info).

    `run(cmd, timeout)` executes the commands; DiskSmartWorker passes its
    interruptible _run_command."""
    run = run or _run_capture
    smartctl = shutil.which("smartctl")
    commands = []
    helper = smart_helper()
    if helper:
        commands.append(["sudo", "-n", helper, device])
    if smartctl:
        command = [smartctl, "--all", "--json=o", f"/dev/{device}"]
        commands.append(command)
    if use_sudo and smartctl:
        commands.append(["sudo", "-n", *command])
    if not commands:
        return {}
    data = None
    for candidate in commands:
        try:
            completed = run(candidate, timeout=12)
            data = json.loads(completed.stdout)
            break
        except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
            continue
    return parse_smartctl(data) if isinstance(data, dict) else {}


class DiskSmartWorker(StoppableWorker):
    """Read potentially slow SMART data away from the UI thread."""

    snapshotReady = Signal(dict)

    def __init__(self, devices: list[str], use_sudo: bool = False,
                 interval: float = 60.0, parent=None):
        super().__init__(parent)
        self._devices = devices
        self._use_sudo = use_sudo
        self._interval = interval

    def run(self) -> None:
        try:
            while not self._stop_event.is_set():
                stats = {
                    device: _smartctl_disk_stats(device, self._use_sudo, run=self._run_command)
                    for device in self._devices
                }
                if self._stop_event.is_set():
                    return
                self.snapshotReady.emit(stats)
                # Nothing to read yet: notice a setup that is running right now.
                readable = smart_helper() or shutil.which("smartctl")
                wait_seconds = self._interval if readable else 5.0
                self._stop_event.wait(wait_seconds)
        except WorkerStopped:
            pass


def _unescape_mount_field(text: str) -> str:
    """/proc/self/mountinfo writes a space as \\040, a tab as \\011 and so on."""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), text)


def _disks_of_block(name: str, class_block: str = "/sys/class/block", depth: int = 0) -> list[str]:
    """The whole disks a block device lives on: sda2 -> [sda]; an LVM or LUKS volume
    (dm-0) or a software RAID (md0) -> the disks below it."""
    path = f"{class_block}/{name}"
    if os.path.exists(f"{path}/partition"):
        return [os.path.basename(os.path.dirname(os.path.realpath(path)))]
    try:
        slaves = sorted(os.listdir(f"{path}/slaves"))
    except OSError:
        slaves = []
    if not slaves or depth > 8:
        return [name]
    disks: list[str] = []
    for slave in slaves:
        for disk in _disks_of_block(slave, class_block, depth + 1):
            if disk not in disks:
                disks.append(disk)
    return disks


def mountpoints_by_disk(mountinfo: str = "/proc/self/mountinfo",
                        dev_block: str = "/sys/dev/block",
                        class_block: str = "/sys/class/block") -> dict[str, list[str]]:
    """Disk name (sda, nvme0n1) -> the folders its file systems are mounted at, in mount order.

    A bind mount of a single folder or file (Docker, Snap, Waydroid) is left out: it is
    a view of a file system that is already listed. btrfs subvolumes are kept, they look
    the same in mountinfo but are mounts of their own."""
    try:
        with open(mountinfo, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return {}
    result: dict[str, list[str]] = {}
    for line in lines:
        left, _sep, right = line.partition(" - ")
        fields, rest = left.split(), right.split()
        if len(fields) < 5 or len(rest) < 2:
            continue
        root, mountpoint = _unescape_mount_field(fields[3]), _unescape_mount_field(fields[4])
        fstype, source = rest[0], _unescape_mount_field(rest[1])
        if root != "/" and fstype != "btrfs":
            continue
        # The device number names the block device; btrfs reports a virtual one, so its
        # source path (/dev/sda2, /dev/mapper/root) is used instead.
        block = os.path.realpath(f"{dev_block}/{fields[2]}")
        name = os.path.basename(block) if os.path.exists(f"{block}/dev") else ""
        if not name and source.startswith("/dev/"):
            name = os.path.basename(os.path.realpath(source))
        if not name:
            continue
        for disk in _disks_of_block(name, class_block):
            mounts = result.setdefault(disk, [])
            if mountpoint not in mounts:
                mounts.append(mountpoint)
    return result


def list_physical_disks() -> list[dict]:
    """Enumerate physical block devices, like Windows Task Manager's Disk 0/1/...."""
    disks: list[dict] = []
    base = "/sys/block"
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return disks

    partitions_by_disk = mountpoints_by_disk()

    for name in names:
        if re.match(r"^(loop|ram|zram|sr\d*|dm-)", name):
            continue
        dev_path = f"{base}/{name}"
        size_str = _read_sysfs_str(f"{dev_path}/size")
        size_bytes = int(size_str) * 512 if size_str and size_str.isdigit() else 0
        if size_bytes <= 0:
            continue

        model = _read_sysfs_str(f"{dev_path}/device/model") or name
        rotational = _read_sysfs_str(f"{dev_path}/queue/rotational")
        is_nvme = name.startswith("nvme")
        is_usb = "usb" in os.path.realpath(dev_path)

        if is_nvme:
            kind = "NVMe SSD"
        elif rotational == "0":
            kind = "SSD"
        else:
            kind = "HDD"
        interface = "USB" if is_usb else ("NVMe" if is_nvme else "SATA")

        used_bytes = total_bytes = 0
        for mount in partitions_by_disk.get(name, []):
            try:
                usage = psutil.disk_usage(mount)
            except OSError:
                continue
            used_bytes += usage.used
            total_bytes += usage.total

        disks.append({
            "device": name,
            "model": model,
            "kind": kind,
            "interface": interface,
            "size_bytes": size_bytes,
            "used_bytes": used_bytes,
            "total_bytes": total_bytes or size_bytes,
            "temp_c": _read_disk_temp_c(dev_path),
            "mountpoints": partitions_by_disk.get(name, []),
        })
    return disks


def disk_usage_for_mounts(mountpoints: list[str]) -> tuple[int, int]:
    """Sum (used_bytes, total_bytes) across the given mountpoints."""
    used = total = 0
    for mount in mountpoints:
        try:
            usage = psutil.disk_usage(mount)
        except OSError:
            continue
        used += usage.used
        total += usage.total
    return used, total


def disk_io_counters_per_device() -> dict[str, dict]:
    """Per-physical-disk IO counters (read/write bytes + busy time for activity %)."""
    try:
        counters = psutil.disk_io_counters(perdisk=True)
    except OSError:
        return {}
    return {
        name: {
            "read_bytes": c.read_bytes,
            "write_bytes": c.write_bytes,
            "busy_time_ms": getattr(c, "busy_time", None),
        }
        for name, c in counters.items()
    }


def _master_interface(name: str) -> str | None:
    """The bridge or bond a network interface is a port of, if any."""
    try:
        return os.path.basename(os.readlink(f"/sys/class/net/{name}/master"))
    except OSError:
        return None


def get_primary_network_info() -> dict | None:
    """Pick the busiest non-virtual, up network interface and report its details."""
    ignore_prefixes = ("lo", "docker", "veth", "br-", "virbr", "tun", "tap")
    try:
        io_counters = psutil.net_io_counters(pernic=True)
        if_stats = psutil.net_if_stats()
        if_addrs = psutil.net_if_addrs()
    except OSError:
        return None

    candidates = [
        name for name in io_counters
        if not name.startswith(ignore_prefixes)
        and if_stats.get(name) and if_stats[name].isup
    ]
    if not candidates:
        return None
    best = max(candidates, key=lambda n: io_counters[n].bytes_sent + io_counters[n].bytes_recv)

    ipv4 = None
    # A card in a bridge or bond (Proxmox: nic0 in vmbr0) has no address of its own;
    # the bridge it hangs on carries it.
    name, seen = best, set()
    while name and name not in seen and ipv4 is None:
        seen.add(name)
        for addr in if_addrs.get(name, []):
            if addr.family == socket.AF_INET:
                ipv4 = addr.address
                break
        name = _master_interface(name)

    speed = if_stats[best].speed
    return {"name": best, "speed_mbps": speed if speed > 0 else None, "ipv4": ipv4}


def _read_number(path: str) -> float | None:
    try:
        with open(path) as f:
            return float(f.read().strip())
    except (OSError, ValueError):
        return None


def _sensor_value(filename: str, value: float) -> tuple[float, str]:
    if filename.startswith("temp"):
        return value / 1000, "°C"
    if filename.startswith("fan"):
        return value, "RPM"
    if filename.startswith("in"):
        return value / 1000, "V"
    if filename.startswith("curr"):
        return value / 1000, "A"
    if filename.startswith("power"):
        return value / 1_000_000, "W"
    if filename.startswith("energy"):
        return value / 1_000_000, "J"
    if filename.startswith("humidity"):
        return value / 1000, "%"
    if filename.startswith("freq"):  # hwmon reports clocks in Hz (e.g. amdgpu sclk/mclk)
        return value / 1_000_000, "MHz"
    return value, ""


def _hwmon_sensors(ram: bool) -> list[dict[str, str | float]]:
    """The hwmon sensors on the memory modules (ram=True) or on everything else."""
    sensors: list[dict[str, str | float]] = []
    for hwmon_path in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        chip = _read_sysfs_str(f"{hwmon_path}/name") or os.path.basename(hwmon_path)
        if _is_ram_chip(chip) != ram:
            continue
        for input_path in sorted(glob.glob(f"{hwmon_path}/*_input")):
            value = _read_number(input_path)
            if value is None:
                continue
            filename = os.path.basename(input_path)
            prefix = filename.removesuffix("_input")
            label = _read_sysfs_str(f"{hwmon_path}/{prefix}_label") or prefix
            scaled, unit = _sensor_value(prefix, value)
            sensors.append({
                "category": N_("Hardware monitor"), "name": f"{chip}: {label}",
                "value": scaled, "unit": unit, "source": input_path,
            })
    return sensors


def list_ram_sensors() -> list[dict[str, str | float]]:
    """The sensors on the memory modules, which the memory view shows."""
    return _hwmon_sensors(ram=True)


def list_hardware_sensors() -> list[dict[str, str | float]]:
    """Read every Linux hardware sensor endpoint without root access, except the memory modules."""
    sensors = _hwmon_sensors(ram=False)

    for zone_path in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        value = _read_number(f"{zone_path}/temp")
        if value is None:
            continue
        zone_type = _read_sysfs_str(f"{zone_path}/type") or os.path.basename(zone_path)
        sensors.append({
            "category": N_("Thermal zone"), "name": zone_type,
            "value": value / 1000, "unit": "°C", "source": f"{zone_path}/temp",
        })

    for energy_path in sorted(glob.glob("/sys/class/powercap/*/energy_uj")):
        value = _read_number(energy_path)
        if value is None:
            continue
        zone = os.path.dirname(energy_path)
        name = _read_sysfs_str(f"{zone}/name") or os.path.basename(zone)
        sensors.append({
            "category": N_("Energy"), "name": name,
            "value": value / 1_000_000, "unit": "J", "source": energy_path,
        })

    for supply_path in sorted(glob.glob("/sys/class/power_supply/*")):
        supply_type = _read_sysfs_str(f"{supply_path}/type") or N_("Power supply")
        for filename in ("capacity", "voltage_now", "current_now", "power_now", "temp"):
            path = f"{supply_path}/{filename}"
            value = _read_number(path)
            if value is None:
                continue
            if filename == "capacity":
                scaled, unit = value, "%"
            elif filename == "voltage_now":
                scaled, unit = value / 1_000_000, "V"
            elif filename == "current_now":
                scaled, unit = value / 1_000_000, "A"
            elif filename == "power_now":
                scaled, unit = value / 1_000_000, "W"
            else:
                scaled, unit = value / 10, "°C"
            sensors.append({
                "category": supply_type, "name": f"{os.path.basename(supply_path)}: {filename}",
                "value": scaled, "unit": unit, "source": path,
            })

    return sensors


@dataclass
class ProcessRow:
    pid: int
    name: str
    username: str
    status: str
    cpu_percent: float
    memory_mb: float
    num_threads: int
    gpu_percent: float | None = None  # None = no supported GPU monitoring backend found
    gpu_vram_mb: float | None = None
    swap_mb: float | None = None  # None = could not be read
    disk_mb_s: float | None = None  # read + written, None = not allowed to read
    net_mbit_s: float | None = None  # TCP traffic, None = not measurable


# One TCP socket in "ss -tinpH" output: the socket line names the owning processes, the
# indented line after it carries the byte counters.
_SS_PID_RE = re.compile(r"pid=(\d+)")
_SS_BYTES_RE = re.compile(r"\bbytes_(?:sent|received):(\d+)")


def parse_ss_sockets(text: str) -> dict[tuple[str, str], tuple[int, int]]:
    """(local, peer) address -> (pid, bytes sent + received) for every TCP socket that
    "ss -tinpH" could match to a process (only the user's own ones without root)."""
    sockets: dict[tuple[str, str], tuple[int, int]] = {}
    key: tuple[str, str] | None = None
    pid: int | None = None
    for line in text.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            fields = line.split()
            match = _SS_PID_RE.search(line)
            key = (fields[3], fields[4]) if len(fields) >= 5 else None
            pid = int(match.group(1)) if match else None
            continue
        if key is None or pid is None:
            continue
        sockets[key] = (pid, sum(int(value) for value in _SS_BYTES_RE.findall(line)))
        key = pid = None
    return sockets


class ProcessNetworkSampler:
    """Per-process network rate from the byte counters of the TCP sockets.

    Linux keeps no per-process traffic counters, so this sums what each process's TCP
    sockets moved since the last call. UDP (e.g. QUIC) carries no counters and is missed;
    the column header shows the exact total of the network adapters instead."""

    def __init__(self):
        # The kernel's socket counters directly (netlink): ss costs about 60 ms of CPU
        # per call. ss only where netlink does not work.
        self._netlink = tcp_diag.TcpSocketReader() if tcp_diag.available() else None
        self._ss = shutil.which("ss")
        self._previous: dict | None = None
        self._previous_time = 0.0

    def available(self) -> bool:
        return self._netlink is not None or self._ss is not None

    def _read_sockets(self) -> dict | None:
        """socket -> (pid or None, bytes sent + received); None if it can't be read."""
        if self._netlink is not None:
            try:
                return self._netlink.read()
            except OSError:
                self._netlink = None
        if self._ss is None:
            return None
        try:
            text = subprocess.run(
                # Linux cuts process names at 15 bytes, also in the middle of a character.
                [self._ss, "-tinpH"], capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=2,
            ).stdout
        except (subprocess.TimeoutExpired, OSError):
            return None
        return parse_ss_sockets(text)

    def poll(self) -> dict[int, float]:
        """pid -> Mbit/s since the last call; empty on the first call."""
        current = self._read_sockets()
        if current is None:
            return {}
        now = time.monotonic()
        previous, elapsed = self._previous, now - self._previous_time
        self._previous, self._previous_time = current, now
        if previous is None or elapsed <= 0:
            return {}
        moved: dict[int, int] = {}
        for key, (pid, total) in current.items():
            if pid is None:
                continue  # owner not found (yet): remembered for the next call
            before = previous.get(key)
            # A socket opened since the last call moved all its bytes in this interval;
            # one whose owner was only found now moved what it moved since the last call.
            delta = total - before[1] if before and before[0] in (pid, None) else total
            if delta > 0:
                moved[pid] = moved.get(pid, 0) + delta
        return {pid: value * 8 / elapsed / 1_000_000 for pid, value in moved.items()}


def process_and_thread_count(proc_base: str = "/proc") -> tuple[int, int]:
    """Number of processes and of threads, without reading every process: the threads
    are the scheduler's task count in loadavg ("1/1234")."""
    try:
        processes = sum(1 for name in os.listdir(proc_base) if name.isdigit())
    except OSError:
        processes = 0
    try:
        with open(f"{proc_base}/loadavg", encoding="ascii") as loadavg:
            threads = int(loadavg.read().split()[3].split("/")[1])
    except (OSError, IndexError, ValueError):
        threads = 0
    return processes, threads


_CLOCK_TICKS = os.sysconf("SC_CLK_TCK")
_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
# The state letters of /proc/<pid>/stat as psutil names them.
_PROC_STATUSES = {
    "R": "running", "S": "sleeping", "D": "disk-sleep", "T": "stopped", "t": "tracing-stop",
    "Z": "zombie", "X": "dead", "x": "dead", "K": "wake-kill", "W": "waking", "I": "idle",
    "P": "parked",
}


def _read_process_stat(pid: int) -> tuple[str, str, float, int, int] | None:
    """(name, status, CPU seconds, start time in ticks, resident bytes) of one process
    from /proc/<pid>/stat; None once it is gone. What psutil reads two files for, at a
    fraction of its cost per process."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as stat:
            data = stat.read()
    except OSError:
        return None
    # The name may hold spaces and brackets: it ends at the last ")".
    name_start, name_end = data.find(b"("), data.rfind(b")")
    if name_start < 0 or name_end < name_start:
        return None
    fields = data[name_end + 2:].split()
    try:
        state = fields[0].decode("ascii", "replace")
        cpu_seconds = (int(fields[11]) + int(fields[12])) / _CLOCK_TICKS
        start_ticks = int(fields[19])
        rss = int(fields[21]) * _PAGE_SIZE
    except (IndexError, ValueError):
        return None
    name = data[name_start + 1:name_end].decode("utf-8", "replace")
    return name, _PROC_STATUSES.get(state, state), cpu_seconds, start_ticks, rss


def _status_field(data: bytes, key: bytes) -> int | None:
    """The first number after `key` in a /proc status file, None without that line."""
    start = data.find(key)
    if start < 0:
        return None
    end = data.find(b"\n", start + 1)
    return int(data[start + len(key):end if end >= 0 else None].split()[0])


def _process_status(pid: int) -> tuple[int | None, int | None, float, int] | None:
    """(real uid, threads, swap in MB, resident bytes) of one process from
    /proc/<pid>/status, which is world-readable; None if it can't be read. Kernel
    threads have no VmSwap/VmRSS line and no memory. VmRSS is exact, like statm; the
    rss field of /proc/<pid>/stat can be off by a megabyte or two."""
    try:
        with open(f"/proc/{pid}/status", "rb") as status:
            data = b"\n" + status.read()  # every key, the first line's too, after a \n
    except OSError:
        return None
    try:
        uid = _status_field(data, b"\nUid:")
        threads = _status_field(data, b"\nThreads:")
        swap = _status_field(data, b"\nVmSwap:")
        rss_kib = _status_field(data, b"\nVmRSS:")
    except (ValueError, IndexError):
        return None
    swap = swap / 1024 if swap is not None else 0.0
    return uid, threads, swap, (rss_kib or 0) * 1024


def _process_swap_mb(pid: int) -> float | None:
    """Swap used by one process; None if it can't be read."""
    fields = _process_status(pid)
    return fields[2] if fields is not None else None


class ProcessWorker(StoppableWorker):
    """Polls all processes in a background thread and emits ready-to-display rows."""

    rowsReady = Signal(list)
    # (processes, threads) while paused, for the status bar.
    countsReady = Signal(int, int)

    def __init__(self, interval: float = 1.0, parent=None):
        super().__init__(parent)
        self._interval = interval
        # Back-pressure: the next batch is only collected once the GUI has handled the
        # previous one (mark_consumed). Every queued rowsReady keeps its whole row list
        # alive, so without this a stalled GUI thread lets the queue grow without limit.
        self._consumed = threading.Event()
        self._consumed.set()
        self._procs: dict[int, psutil.Process] = {}
        self._gpu_monitor = GpuMonitor()
        self._network = ProcessNetworkSampler()
        # pid -> (bytes read + written, time) of the previous round, for the disk rate.
        self._disk_bytes: dict[int, tuple[int, float]] = {}
        # uid -> name: psutil asks the user database again for every process and round.
        self._usernames: dict[int, str] = {}
        # pid -> (CPU seconds, time, start ticks) of the previous round, for CPU %.
        self._cpu_times: dict[int, tuple[float, float, int]] = {}
        # (pid, start ticks) -> full name of a process whose 15-byte name was cut.
        self._long_names: dict[tuple[int, int], str] = {}

    def _cpu_percent(self, pid: int, cpu_seconds: float, start_ticks: int) -> float:
        """Like psutil's cpu_percent(interval=None): % of one CPU since the last round,
        0.0 the first time (or when the pid now belongs to another process)."""
        now = time.monotonic()
        previous = self._cpu_times.get(pid)
        self._cpu_times[pid] = (cpu_seconds, now, start_ticks)
        if previous is None or previous[2] != start_ticks or now <= previous[1]:
            return 0.0
        return max(0.0, (cpu_seconds - previous[0]) / (now - previous[1]) * 100)

    def _long_name(self, proc: psutil.Process, start_ticks: int) -> str:
        key = (proc.pid, start_ticks)
        name = self._long_names.get(key)
        if name is None:
            name = self._long_names[key] = proc.name()
        return name

    def _username(self, proc: psutil.Process, uid: int | None = None) -> str:
        if uid is None:
            uid = proc.uids().real
        name = self._usernames.get(uid)
        if name is None:
            try:
                name = pwd.getpwuid(uid).pw_name
            except KeyError:
                name = str(uid)  # like psutil: no entry in the user database
            self._usernames[uid] = name
        return name

    def set_interval(self, seconds: float) -> None:
        self._interval = seconds

    def mark_consumed(self) -> None:
        self._consumed.set()

    def run(self) -> None:
        # Prime cpu_percent() for every currently running process so the first
        # real reading is accurate instead of blocking. A short warm-up delay
        # (well under the refresh interval) lets the first real values show up
        # almost immediately instead of waiting a full interval for nothing.
        primed = False
        while not self._stop_event.is_set():
            if self.is_paused():
                # Nobody sees the list: only the two numbers of the status bar, which
                # cost two small reads instead of a pass over every process.
                primed = False
                self.countsReady.emit(*process_and_thread_count())
            elif not primed:
                self._prime()
                primed = True
                if self._wait_turn(0.25):
                    return
                continue
            elif self._consumed.is_set():
                self._sync_process_table()
                rows = self._collect_rows()
                self._consumed.clear()
                self.rowsReady.emit(rows)
            if self._wait_turn(self._interval):
                return

    def _prime(self) -> None:
        """CPU % since now: after a pause the first value would be the average of it."""
        self._sync_process_table()
        for pid in self._procs:
            stat = _read_process_stat(pid)
            if stat is not None:
                self._cpu_percent(pid, stat[2], stat[3])

    def _sync_process_table(self) -> None:
        current_pids = set(psutil.pids())
        known_pids = set(self._procs.keys())

        gone = known_pids - current_pids
        for pid in gone:
            self._procs.pop(pid, None)
            self._disk_bytes.pop(pid, None)
            self._cpu_times.pop(pid, None)
        if gone and self._long_names:
            self._long_names = {key: name for key, name in self._long_names.items()
                                if key[0] in current_pids}

        for pid in current_pids - known_pids:
            try:
                # CPU % starts with the first round that sees it (see _cpu_percent).
                self._procs[pid] = psutil.Process(pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

    def _collect_rows(self) -> list[ProcessRow]:
        gpu_usage = self._gpu_monitor.poll()
        has_gpu_backend = self._gpu_monitor.available()
        network = self._network.poll()
        has_network = self._network.available()
        rows: list[ProcessRow] = []
        for pid, proc in list(self._procs.items()):
            stat = _read_process_stat(pid)
            fields = _process_status(pid)
            if stat is None:
                self._procs.pop(pid, None)
                continue
            comm, status, cpu_seconds, start_ticks, rss = stat
            cpu = self._cpu_percent(pid, cpu_seconds, start_ticks)
            uid, threads, swap, status_rss = fields or (None, None, None, None)
            try:
                # Linux keeps 15 bytes of the name: psutil completes longer ones.
                name = comm if len(comm) < 15 else self._long_name(proc, start_ticks)
                username = self._username(proc, uid)
                if threads is None:
                    threads = proc.num_threads()
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                self._procs.pop(pid, None)
                continue
            mem = (status_rss if status_rss is not None else rss) / (1024 * 1024)
            disk = self._disk_rate(pid, proc)
            gpu_info = gpu_usage.get(pid)
            rows.append(
                ProcessRow(
                    pid=pid,
                    name=name,
                    username=username,
                    status=status,
                    cpu_percent=cpu,
                    memory_mb=mem,
                    num_threads=threads,
                    gpu_percent=(gpu_info or {}).get("gpu_percent", 0.0) if has_gpu_backend else None,
                    gpu_vram_mb=(gpu_info or {}).get("vram_mb", 0.0) if has_gpu_backend else None,
                    swap_mb=swap,
                    disk_mb_s=disk,
                    # Other users' sockets can't be matched to a process without root.
                    net_mbit_s=network.get(pid, 0.0) if has_network and disk is not None else None,
                )
            )
        return rows

    def _disk_rate(self, pid: int, proc: psutil.Process) -> float | None:
        """MB/s the process read from and wrote to storage since the last round; None
        where the counters are not readable (other users' processes without root)."""
        try:
            counters = proc.io_counters()
        except (psutil.Error, AttributeError, OSError):
            return None
        total = counters.read_bytes + counters.write_bytes
        now = time.monotonic()
        previous = self._disk_bytes.get(pid)
        self._disk_bytes[pid] = (total, now)
        if previous is None or now <= previous[1]:
            return 0.0
        return max(0, total - previous[0]) / (now - previous[1]) / (1024 * 1024)


def _per_core_freqs_mhz() -> list[float]:
    try:
        return [freq.current for freq in psutil.cpu_freq(percpu=True)]
    except (AttributeError, OSError, NotImplementedError):
        return []


def system_snapshot() -> dict:
    """Cheap aggregate system stats safe to call directly on the UI thread."""
    vm = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    disk_io = psutil.disk_io_counters()
    net = psutil.net_io_counters()
    freq = psutil.cpu_freq()
    ccd_temps = get_ccd_temperatures()
    return {
        "cpu_percent": psutil.cpu_percent(interval=None),
        "cpu_per_core": psutil.cpu_percent(interval=None, percpu=True),
        "cpu_freq_mhz": freq.current if freq else None,
        "cpu_freq_max_mhz": freq.max if freq else None,
        "cpu_cores_physical": psutil.cpu_count(logical=False) or 0,
        "cpu_cores_logical": psutil.cpu_count(logical=True) or 0,
        "cpu_sockets": get_cpu_socket_count(),
        "cpu_freq_per_core_mhz": _per_core_freqs_mhz(),
        "ccd_temps_c": ccd_temps,
        "ccd_cpus": get_ccd_cpu_groups(len(ccd_temps)),
        "process_count": len(psutil.pids()),
        "uptime_seconds": time.time() - psutil.boot_time(),
        "mem_percent": vm.percent,
        "mem_used_gb": (vm.total - vm.available) / (1024**3),
        "mem_available_gb": vm.available / (1024**3),
        "mem_total_gb": vm.total / (1024**3),
        "mem_cached_gb": getattr(vm, "cached", 0) / (1024**3),
        "disk_percent": disk.percent,
        "disk_used_gb": disk.used / (1024**3),
        "disk_total_gb": disk.total / (1024**3),
        "disk_read_bytes": disk_io.read_bytes if disk_io else 0,
        "disk_write_bytes": disk_io.write_bytes if disk_io else 0,
        "net_sent": net.bytes_sent,
        "net_recv": net.bytes_recv,
    }


@dataclass
class DockerContainerRow:
    id: str
    name: str
    image: str
    status: str
    running: bool
    cpu_percent: float
    memory_mb: float
    memory_limit_mb: float
    memory_percent: float
    gpu_percent: float | None = None  # None = no supported GPU monitoring backend found
    gpu_vram_mb: float | None = None


_MEM_UNIT_RE = re.compile(r"([\d.]+)\s*([KMGT]?i?B)")
_MEM_UNIT_FACTORS_MB = {
    "B": 1 / (1024 * 1024), "KB": 1 / 1024, "KiB": 1 / 1024,
    "MB": 1, "MiB": 1, "GB": 1024, "GiB": 1024, "TB": 1024 * 1024, "TiB": 1024 * 1024,
}


def _parse_mem_to_mb(value: str) -> float:
    match = _MEM_UNIT_RE.match(value.strip())
    if not match:
        return 0.0
    number, unit = match.groups()
    return float(number) * _MEM_UNIT_FACTORS_MB.get(unit, 1.0)


# Names the fields instead of using `{{json .}}`: that one includes .Size, which makes the daemon
# measure every container's disk usage first. With large containers that takes longer than the
# timeout of the call, and the tab would stay empty although Docker works.
_DOCKER_PS_FORMAT = (
    '{"ID":{{json .ID}},"Names":{{json .Names}},"Image":{{json .Image}},"Status":{{json .Status}}}'
)
_DOCKER_RETRY_SECONDS = 5.0


class DockerWorker(StoppableWorker):
    """Polls `docker ps` / `docker stats` in a background thread so the Docker tab
    never blocks the UI. Emits `unavailable` once if the docker CLI is missing and
    stops. If the daemon can't be reached (e.g. no permission / daemon not running)
    it emits `unavailable` and keeps trying, so the tab recovers on its own."""

    rowsReady = Signal(list)
    unavailable = Signal(str)

    def __init__(self, interval: float = 2.0, parent=None):
        super().__init__(parent)
        self._interval = interval
        self._docker = shutil.which("docker")
        self._gpu_monitor = GpuMonitor()

    def run(self) -> None:
        if not self._docker:
            self.unavailable.emit(N_("Docker is not installed or not in PATH."))
            return
        try:
            while not self._stop_event.is_set():
                if self.is_paused():
                    # The tab is hidden: set_paused(False) ends the wait at once.
                    if self._wait_turn(max(0.1, self._interval)):
                        return
                    continue
                rows, error = self._collect_rows()
                if self._stop_event.is_set():
                    return
                if error:
                    self.unavailable.emit(error)
                    self._wait_turn(max(_DOCKER_RETRY_SECONDS, self._interval))
                    continue
                self.rowsReady.emit(rows)
                self._wait_turn(max(0.1, self._interval))
        except WorkerStopped:
            pass

    def _collect_rows(self) -> tuple[list[DockerContainerRow], str]:
        if not self._docker:
            return [], N_("Docker is not installed or not in PATH.")
        try:
            ps_out = self._run_command(
                [self._docker, "ps", "-a", "--format", _DOCKER_PS_FORMAT],
                timeout=5, stderr=subprocess.STDOUT, check=True,
            ).stdout
        except subprocess.CalledProcessError as exc:
            return [], (exc.output or str(exc)).strip()
        except (subprocess.TimeoutExpired, OSError) as exc:
            return [], str(exc)

        try:
            containers = [json.loads(line) for line in ps_out.splitlines() if line.strip()]
        except ValueError as exc:
            return [], str(exc)

        stats: dict[str, dict] = {}
        try:
            stats_out = self._run_command(
                [self._docker, "stats", "--no-stream", "--format", "{{json .}}"],
                timeout=5, stderr=subprocess.DEVNULL, check=True,
            ).stdout
            for line in stats_out.splitlines():
                if line.strip():
                    entry = json.loads(line)
                    stats[entry["ID"]] = entry
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError,
                ValueError, KeyError, TypeError):
            pass  # no running containers, or `docker stats` unsupported - CPU/Mem stay 0

        has_gpu_backend = self._gpu_monitor.available()
        gpu_usage_by_pid = self._gpu_monitor.poll() if has_gpu_backend else {}

        rows: list[DockerContainerRow] = []
        for container in containers:
            cid = container.get("ID", "")
            status_text = container.get("Status", "")
            running = status_text.lower().startswith("up")
            stat = stats.get(cid)
            cpu = mem_mb = mem_limit_mb = mem_percent = 0.0
            if stat:
                try:
                    cpu = float((stat.get("CPUPerc") or "0%").rstrip("%") or 0)
                    mem_percent = float((stat.get("MemPerc") or "0%").rstrip("%") or 0)
                except ValueError:
                    pass  # docker prints "--" while a container starts or stops
                usage_parts = (stat.get("MemUsage") or "0B / 0B").split("/")
                if len(usage_parts) == 2:
                    mem_mb = _parse_mem_to_mb(usage_parts[0])
                    mem_limit_mb = _parse_mem_to_mb(usage_parts[1])

            gpu_percent = gpu_vram_mb = None
            if has_gpu_backend and running:
                gpu_percent = gpu_vram_mb = 0.0
                for pid in self._container_pids(cid):
                    info = gpu_usage_by_pid.get(pid)
                    if info:
                        gpu_percent += info.get("gpu_percent", 0.0)
                        gpu_vram_mb += info.get("vram_mb", 0.0)

            rows.append(
                DockerContainerRow(
                    id=cid,
                    name=container.get("Names", cid),
                    image=container.get("Image", ""),
                    status=status_text,
                    running=running,
                    cpu_percent=cpu,
                    memory_mb=mem_mb,
                    memory_limit_mb=mem_limit_mb,
                    memory_percent=mem_percent,
                    gpu_percent=gpu_percent,
                    gpu_vram_mb=gpu_vram_mb,
                )
            )
        return rows, ""

    def _container_pids(self, container_id: str) -> list[int]:
        """Host-side PIDs of processes running inside a container, via `docker top`."""
        try:
            out = self._run_command(
                [self._docker, "top", container_id],
                timeout=3, stderr=subprocess.DEVNULL, check=True,
            ).stdout
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            return []
        lines = out.splitlines()
        if len(lines) < 2:
            return []
        header = lines[0].split()
        try:
            pid_col = header.index("PID")
        except ValueError:
            return []
        pids = []
        for line in lines[1:]:
            parts = line.split()
            if pid_col < len(parts):
                try:
                    pids.append(int(parts[pid_col]))
                except ValueError:
                    continue
        return pids


# `docker stop` waits 10 s for the container before it kills it, `restart` does that and starts it
# again; a slow daemon adds more. The call runs in DockerActionWorker, so a generous limit is fine.
_DOCKER_ACTION_TIMEOUT = 60


def docker_container_action(container_id: str, action: str, run_command=None) -> tuple[bool, str]:
    """Run a docker lifecycle action ('start', 'stop', 'restart' or 'rm') on a container.

    Takes seconds (`docker stop` waits for the container), so never call it on the UI
    thread: DockerActionWorker runs it and passes its interruptible run_command."""
    docker = shutil.which("docker")
    if not docker:
        return False, N_("Docker is not installed.")
    cmd = [docker, "rm", "-f", container_id] if action == "rm" else [docker, action, container_id]
    try:
        if run_command is None:
            subprocess.run(cmd, check=True, capture_output=True, text=True,
                           timeout=_DOCKER_ACTION_TIMEOUT)
        else:
            run_command(cmd, timeout=_DOCKER_ACTION_TIMEOUT, check=True)
        return True, ""
    except subprocess.CalledProcessError as exc:
        return False, (exc.stderr or str(exc)).strip()
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, str(exc)



class DockerActionWorker(StoppableWorker):
    """Runs one docker_container_action off the UI thread and reports it in `done`
    (action, ok, error). stop() only ends the docker CLI; the daemon finishes the action."""

    done = Signal(str, bool, str)

    def __init__(self, container_id: str, action: str, parent=None):
        super().__init__(parent)
        self._container_id = container_id
        self._action = action

    def run(self) -> None:
        try:
            ok, error = docker_container_action(self._container_id, self._action, self._run_command)
        except WorkerStopped:
            return
        self.done.emit(self._action, ok, error)

def kill_processes(pids: list[int]) -> tuple[bool, str]:
    """End the given processes together with all their child processes.

    SIGTERM first so programs can save and clean up, then SIGKILL for everything still
    alive after a second - a hung program or one that ignores SIGTERM cannot survive."""
    own_pid = os.getpid()
    targets: dict[int, psutil.Process] = {}
    try:
        for pid in pids:
            try:
                proc = psutil.Process(pid)
                family = [proc, *proc.children(recursive=True)]
            except psutil.NoSuchProcess:
                continue
            for member in family:
                if member.pid != own_pid:
                    targets[member.pid] = member
        denied = False
        for send in (psutil.Process.terminate, psutil.Process.kill):
            signalled = []
            for proc in targets.values():
                try:
                    send(proc)
                    signalled.append(proc)
                except psutil.NoSuchProcess:
                    continue
                except psutil.AccessDenied:
                    denied = True
            _gone, alive = psutil.wait_procs(signalled, timeout=1)
            if not alive:
                break
            targets = {proc.pid: proc for proc in alive}
    except psutil.AccessDenied:
        return False, N_("Access denied (permission required)")
    except Exception as exc:  # pragma: no cover - defensive
        return False, str(exc)
    if denied:
        return False, N_("Access denied (permission required)")
    return True, ""


_AUTOSTART_USER_DIR = str(autostart_dir())


def _autostart_system_dirs() -> list[str]:
    xdg_dirs = os.environ.get("XDG_CONFIG_DIRS", "/etc/xdg").split(":")
    return [os.path.join(d, "autostart") for d in xdg_dirs if d]


@dataclass
class AutostartEntry:
    filename: str
    name: str
    command: str
    comment: str
    enabled: bool
    source: str  # "user" or "system", also in the snapshot; the page words it
    path: str


def _parse_desktop_entry(path: str) -> dict[str, str]:
    """Minimal .desktop [Desktop Entry] key=value reader (freedesktop autostart spec)."""
    values: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            in_section = False
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("["):
                    in_section = line == "[Desktop Entry]"
                    continue
                if in_section and "=" in line:
                    key, _, value = line.partition("=")
                    values[key.strip()] = value.strip()
    except OSError:
        pass
    return values


def list_autostart_entries() -> list[AutostartEntry]:
    """Merge system (/etc/xdg/autostart, $XDG_CONFIG_DIRS) and user (~/.config/autostart)
    autostart entries; a user file with the same name overrides the system one, per spec."""
    candidates: dict[str, tuple[str, str]] = {}
    # The first folder of $XDG_CONFIG_DIRS matters most, so it is read last.
    for directory in reversed(_autostart_system_dirs()):
        try:
            for fn in os.listdir(directory):
                if fn.endswith(".desktop"):
                    candidates[fn] = (os.path.join(directory, fn), "system")
        except OSError:
            continue
    try:
        for fn in os.listdir(_AUTOSTART_USER_DIR):
            if fn.endswith(".desktop"):
                candidates[fn] = (os.path.join(_AUTOSTART_USER_DIR, fn), "user")
    except OSError:
        pass

    entries: list[AutostartEntry] = []
    for filename, (path, source) in candidates.items():
        values = _parse_desktop_entry(path)
        hidden = values.get("Hidden", "false").lower() == "true"
        gnome_enabled = values.get("X-GNOME-Autostart-enabled", "true").lower() != "false"
        entries.append(
            AutostartEntry(
                filename=filename,
                name=values.get("Name", filename.removesuffix(".desktop")),
                command=values.get("Exec", ""),
                comment=values.get("Comment", ""),
                enabled=not hidden and gnome_enabled,
                source=source,
                path=path,
            )
        )
    entries.sort(key=lambda e: e.name.lower())
    return entries


def set_autostart_enabled(entry: AutostartEntry, enabled: bool) -> tuple[bool, str]:
    """Enable/disable an autostart entry. System entries are never edited directly;
    instead a per-user override copy is created in ~/.config/autostart (XDG spec)."""
    allowed_dirs = [os.path.realpath(d) for d in (_AUTOSTART_USER_DIR, *_autostart_system_dirs())]
    source_dir = os.path.dirname(os.path.realpath(entry.path))
    if (os.path.basename(entry.filename) != entry.filename
            or not entry.filename.endswith(".desktop")
            or source_dir not in allowed_dirs):
        # Never edit a file outside the XDG autostart folders, whatever the entry says.
        return False, N_("Invalid autostart entry")
    try:
        os.makedirs(_AUTOSTART_USER_DIR, exist_ok=True)
        target_path = entry.path
        if entry.source == "system":
            target_path = os.path.join(_AUTOSTART_USER_DIR, entry.filename)
            if not os.path.exists(target_path):
                shutil.copyfile(entry.path, target_path)

        # surrogateescape: bytes that are not UTF-8 are written back unchanged.
        with open(target_path, encoding="utf-8", errors="surrogateescape") as f:
            lines = f.readlines()

        # Every desktop follows Hidden; KDE, Xfce and systemd ignore the GNOME key.
        flags = ["X-GNOME-Autostart-enabled=true\n"] if enabled else [
            "Hidden=true\n", "X-GNOME-Autostart-enabled=false\n"]
        new_lines = []
        in_section = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("["):
                in_section = stripped == "[Desktop Entry]"
                new_lines.append(line if line.endswith("\n") else line + "\n")
                if in_section:
                    # Right below the heading: at the end of the file they would belong
                    # to the last section, e.g. a [Desktop Action ...].
                    new_lines += flags
                continue
            if in_section and stripped.partition("=")[0].strip() in (
                    "Hidden", "X-GNOME-Autostart-enabled"):
                continue  # dropped; the flags above are the single source of truth
            new_lines.append(line)
        if not any(line in flags for line in new_lines):
            return False, N_("Invalid autostart entry")

        with open(target_path, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.writelines(new_lines)
        return True, ""
    except OSError as exc:
        return False, str(exc)

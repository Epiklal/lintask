"""NVIDIA readings straight from NVML (libnvidia-ml.so.1, part of the driver), the library
nvidia-smi itself reads them from.

nvidia-smi is a program of its own: every start costs about 40 ms of CPU, and a round of
readings needs four of them. Through NVML the same values cost well under a millisecond,
which matters on a server that a client asks twice a second. Where the library is missing
or refuses, `load()` returns None and the callers fall back to nvidia-smi.

The values come out in the shapes the nvidia-smi parsers of system_info produce.
"""
from __future__ import annotations

import ctypes
import threading
import time

_SUCCESS = 0
_ERROR_NOT_FOUND = 6
_ERROR_INSUFFICIENT_SIZE = 7
_TEMPERATURE_GPU = 0
_PCIE_TX_BYTES = 0
_PCIE_RX_BYTES = 1
# usedGpuMemory when the driver can't tell (e.g. Windows WDDM, some containers).
_VALUE_NOT_AVAILABLE = 2**64 - 1
_NAME_LENGTH = 96
# Per-process samples of the first poll: the last second, like `nvidia-smi pmon -c 1`.
_FIRST_SAMPLE_WINDOW_US = 1_000_000


class _Utilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _Memory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong)]


class _MemoryV2(ctypes.Structure):
    # Without the memory the driver reserves for itself, like nvidia-smi's memory.used.
    _fields_ = [("version", ctypes.c_uint), ("total", ctypes.c_ulonglong),
                ("reserved", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong)]


_MEMORY_V2_VERSION = ctypes.sizeof(_MemoryV2) | (2 << 24)


class _ProcessInfo(ctypes.Structure):
    # nvmlProcessInfo_t of the _v2 and _v3 calls.
    _fields_ = [("pid", ctypes.c_uint), ("usedGpuMemory", ctypes.c_ulonglong),
                ("gpuInstanceId", ctypes.c_uint), ("computeInstanceId", ctypes.c_uint)]


class _ProcessInfoV1(ctypes.Structure):
    _fields_ = [("pid", ctypes.c_uint), ("usedGpuMemory", ctypes.c_ulonglong)]


class _ProcessSample(ctypes.Structure):
    _fields_ = [("pid", ctypes.c_uint), ("timeStamp", ctypes.c_ulonglong),
                ("smUtil", ctypes.c_uint), ("memUtil", ctypes.c_uint),
                ("encUtil", ctypes.c_uint), ("decUtil", ctypes.c_uint)]


class Nvml:
    """One initialized NVML. Indices are those of nvidia-smi: both count the cards in PCI
    bus order. Every reading returns None (or leaves a value out) when the card or the
    driver can't give it, as nvidia-smi prints "[N/A]" then."""

    def __init__(self, library):
        self._lib = library
        self._lock = threading.Lock()
        self._handles: dict[int, ctypes.c_void_p] = {}
        self._last_sample_us: dict[int, int] = {}
        self._process_functions = [
            (name, struct) for name, struct in (
                ("nvmlDeviceGetComputeRunningProcesses_v3", _ProcessInfo),
                ("nvmlDeviceGetComputeRunningProcesses_v2", _ProcessInfo),
                ("nvmlDeviceGetComputeRunningProcesses", _ProcessInfoV1),
            ) if hasattr(library, name)
        ]

    def _call(self, name: str, *args) -> bool:
        function = getattr(self._lib, name, None)
        return function is not None and function(*args) == _SUCCESS

    def device_count(self) -> int:
        count = ctypes.c_uint()
        for name in ("nvmlDeviceGetCount_v2", "nvmlDeviceGetCount"):
            if self._call(name, ctypes.byref(count)):
                return count.value
        return 0

    def _handle(self, index: int) -> ctypes.c_void_p | None:
        with self._lock:
            handle = self._handles.get(index)
            if handle is None:
                handle = ctypes.c_void_p()
                if not any(self._call(name, ctypes.c_uint(index), ctypes.byref(handle))
                           for name in ("nvmlDeviceGetHandleByIndex_v2",
                                        "nvmlDeviceGetHandleByIndex")):
                    return None
                self._handles[index] = handle
            return handle

    def _uint(self, name: str, handle, *args) -> int | None:
        value = ctypes.c_uint()
        return value.value if self._call(name, handle, *args, ctypes.byref(value)) else None

    def stats(self, index: int) -> dict | None:
        """What _parse_nvidia_row makes of a _NVIDIA_FIELDS row, without the PCIe link
        info, which the caller adds (system_info._pcie_link_info)."""
        handle = self._handle(index)
        if handle is None:
            return None
        name = ctypes.create_string_buffer(_NAME_LENGTH)
        utilization = _Utilization()
        has_utilization = self._call("nvmlDeviceGetUtilizationRates", handle,
                                     ctypes.byref(utilization))
        memory = _MemoryV2(version=_MEMORY_V2_VERSION)
        has_memory = self._call("nvmlDeviceGetMemoryInfo_v2", handle, ctypes.byref(memory))
        if not has_memory:
            memory = _Memory()
            has_memory = self._call("nvmlDeviceGetMemoryInfo", handle, ctypes.byref(memory))
        power_mw = self._uint("nvmlDeviceGetPowerUsage", handle)
        return {
            "name": (name.value.decode("utf-8", "replace")
                     if self._call("nvmlDeviceGetName", handle, name, ctypes.c_uint(_NAME_LENGTH))
                     else ""),
            "percent": float(utilization.gpu) if has_utilization else 0.0,
            "vram_used_mb": memory.used / (1024 * 1024) if has_memory else None,
            "vram_total_mb": memory.total / (1024 * 1024) if has_memory else None,
            "temp_c": _float(self._uint("nvmlDeviceGetTemperature", handle,
                                        ctypes.c_int(_TEMPERATURE_GPU))),
            "power_w": power_mw / 1000 if power_mw is not None else None,
        }

    def pcie_link(self, index: int) -> tuple[str, str, str, str] | None:
        """(current generation, current width, max generation, max width) as nvidia-smi
        prints them: "" for what the card can't tell."""
        handle = self._handle(index)
        if handle is None:
            return None
        values = [self._uint(name, handle) for name in (
            "nvmlDeviceGetCurrPcieLinkGeneration", "nvmlDeviceGetCurrPcieLinkWidth",
            "nvmlDeviceGetMaxPcieLinkGeneration", "nvmlDeviceGetMaxPcieLinkWidth")]
        if all(value is None for value in values):
            return None
        return tuple("" if value is None else str(value) for value in values)

    def engines(self, index: int) -> dict | None:
        """What _parse_nvidia_dmon gives for one GPU: {"engines": {...}, "pcie": {...}}."""
        handle = self._handle(index)
        if handle is None:
            return None
        engines: dict[str, float] = {}
        utilization = _Utilization()
        if self._call("nvmlDeviceGetUtilizationRates", handle, ctypes.byref(utilization)):
            engines["3D"] = float(utilization.gpu)
            engines["Memory Controller"] = float(utilization.memory)
        for label, name in (("Video Encode", "nvmlDeviceGetEncoderUtilization"),
                            ("Video Decode", "nvmlDeviceGetDecoderUtilization"),
                            ("JPEG", "nvmlDeviceGetJpgUtilization")):
            value, period = ctypes.c_uint(), ctypes.c_uint()
            if self._call(name, handle, ctypes.byref(value), ctypes.byref(period)):
                engines[label] = float(value.value)
        pcie: dict[str, float] = {}
        # Each of these samples the bus for about 20 ms (waiting, not computing).
        for key, counter in (("rx_mb_s", _PCIE_RX_BYTES), ("tx_mb_s", _PCIE_TX_BYTES)):
            kb_s = self._uint("nvmlDeviceGetPcieThroughput", handle, ctypes.c_int(counter))
            if kb_s is not None:
                pcie[key] = kb_s / 1024
        return {"engines": engines, "pcie": pcie}

    def processes(self, indices: list[int]) -> dict[int, dict]:
        """What GpuMonitor read from `pmon` and `--query-compute-apps`, for the given GPUs:
        {pid: {"gpu_percent": ..., "vram_mb": ...}}."""
        usage: dict[int, dict] = {}
        for index in indices:
            handle = self._handle(index)
            if handle is None:
                continue
            for pid, percent in self._process_utilization(index, handle).items():
                entry = usage.setdefault(pid, {})
                entry["gpu_percent"] = max(entry.get("gpu_percent", 0.0), percent)
            for pid, vram_mb in self._process_memory(handle).items():
                entry = usage.setdefault(pid, {})
                entry["vram_mb"] = entry.get("vram_mb", 0.0) + vram_mb
        return usage

    def _process_utilization(self, index: int, handle) -> dict[int, float]:
        """Mean SM load of each process over the samples since the last call."""
        now_us = int(time.time() * 1_000_000)
        with self._lock:
            since = self._last_sample_us.get(index, now_us - _FIRST_SAMPLE_WINDOW_US)
            self._last_sample_us[index] = now_us
        function = getattr(self._lib, "nvmlDeviceGetProcessUtilization", None)
        if function is None:
            return {}
        count = ctypes.c_uint(0)
        result = function(handle, None, ctypes.byref(count), ctypes.c_ulonglong(since))
        if result == _ERROR_NOT_FOUND or (result != _ERROR_INSUFFICIENT_SIZE and not count.value):
            return {}
        # New samples may come in between the two calls: room for some more.
        count = ctypes.c_uint(count.value + 16)
        samples = (_ProcessSample * count.value)()
        if function(handle, samples, ctypes.byref(count), ctypes.c_ulonglong(since)) != _SUCCESS:
            return {}
        totals: dict[int, list[float]] = {}
        for sample in samples[:count.value]:
            total = totals.setdefault(sample.pid, [0.0, 0])
            total[0] += sample.smUtil
            total[1] += 1
        return {pid: min(100.0, total / samples_count)
                for pid, (total, samples_count) in totals.items()}

    def _process_memory(self, handle) -> dict[int, float]:
        for name, struct in self._process_functions:
            function = getattr(self._lib, name)
            count = ctypes.c_uint(0)
            result = function(handle, ctypes.byref(count), None)
            if result == _SUCCESS:
                return {}
            if result != _ERROR_INSUFFICIENT_SIZE:
                continue  # e.g. _v3 missing from an older driver's library
            # A process may start between the two calls: room for a few more.
            count = ctypes.c_uint(count.value + 8)
            infos = (struct * count.value)()
            if function(handle, ctypes.byref(count), infos) != _SUCCESS:
                continue
            return {info.pid: (0.0 if info.usedGpuMemory == _VALUE_NOT_AVAILABLE
                               else info.usedGpuMemory / (1024 * 1024))
                    for info in infos[:count.value]}
        return {}


def _float(value: int | None) -> float | None:
    return float(value) if value is not None else None


_loaded: Nvml | None = None
_load_tried = False
_load_lock = threading.Lock()


def load() -> Nvml | None:
    """The process-wide NVML, initialized on first use; None without the NVIDIA driver."""
    global _loaded, _load_tried
    with _load_lock:
        if not _load_tried:
            _load_tried = True
            _loaded = _open()
        return _loaded


def _open() -> Nvml | None:
    try:
        library = ctypes.CDLL("libnvidia-ml.so.1")
    except OSError:
        return None
    init = getattr(library, "nvmlInit_v2", None) or getattr(library, "nvmlInit", None)
    if init is None or init() != _SUCCESS:
        return None
    return Nvml(library)

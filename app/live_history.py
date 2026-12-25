"""The last minute of every live graph, kept outside the pages.

The pages are freed while Lintask sits in the panel and built again on a language change.
Their graphs take their buffers from here, so they show what happened in the meantime
instead of starting empty. While no page exists, sample() keeps the cheap series going:
CPU, every logical processor and CCD, memory, swap, the disks and the network. The GPU
series would need nvidia-smi and the /proc scan, so they start over instead.

Free of Qt: the main window drives sample() with its own timer.
"""
from __future__ import annotations

import time
from collections import deque

import psutil

POINTS = 60
# The memory page draws one point a second, whatever the performance page's interval.
MEMORY_PAGE_SECONDS = 1.0
# Series sample() measures; every other one is reset when the panel sampling starts.
_SAMPLED_PREFIXES = ("cpu", "memory", "core:", "ccd:", "disk:", "network")


def _clamp(value: float) -> float:
    return max(0.0, min(float(value), 100.0))


class LiveHistory:
    def __init__(self, points: int = POINTS):
        self._points = points
        self._series: dict[str, deque[float]] = {}
        self._prev_net: tuple[int, int] | None = None
        self._prev_disk_io: dict[str, dict] = {}
        self._last_memory_page_sample: float | None = None
        # Set by the performance page, used by sample() while the page is gone.
        self.disk_devices: list[str] = []
        self.ccd_groups: list[list[int]] = []

    def series(self, key: str) -> deque[float]:
        """The buffer of one graph, created full of zeros the first time it is asked for."""
        history = self._series.get(key)
        if history is None:
            history = deque([0.0] * self._points, maxlen=self._points)
            self._series[key] = history
        return history

    def reset(self, prefix: str = "") -> None:
        """Zeros for every series whose key starts with `prefix`. In place, so the charts
        that draw a buffer keep drawing it."""
        for key, history in self._series.items():
            if key.startswith(prefix):
                history.clear()
                history.extend([0.0] * self._points)

    def reset_unsampled(self) -> None:
        """Zeros for the series sample() can't continue, so that a graph never joins a
        value from before the panel to the current ones as if no time had passed."""
        for key, history in self._series.items():
            if not key.startswith(_SAMPLED_PREFIXES):
                history.clear()
                history.extend([0.0] * self._points)

    def restart_rates(self) -> None:
        """Forget the last counters: the next ones come from another computer."""
        self._prev_net = None
        self._prev_disk_io.clear()

    def network_rates(self, sent: int, recv: int, elapsed: float) -> tuple[float, float] | None:
        """Send and receive in KBit/s since the previous call; None on the first one."""
        previous, self._prev_net = self._prev_net, (sent, recv)
        if previous is None or elapsed <= 0:
            return None
        # KBit/s (1000-based), as Task Manager shows network throughput.
        return (max(0.0, (sent - previous[0]) * 8 / 1000 / elapsed),
                max(0.0, (recv - previous[1]) * 8 / 1000 / elapsed))

    def disk_rates(self, device: str, io_now: dict | None,
                   elapsed: float) -> tuple[float, float, float]:
        """Active time in % and read/write MB/s of `device` since the previous call."""
        active = read = write = 0.0
        if not io_now or elapsed <= 0:
            return active, read, write
        prev = self._prev_disk_io.get(device)
        if prev:
            if prev.get("busy_time_ms") is not None and io_now.get("busy_time_ms") is not None:
                busy = io_now["busy_time_ms"] - prev["busy_time_ms"]
                active = _clamp(busy / (elapsed * 1000) * 100)
            # Never below 0: the counters start again when a server is rebooted.
            read = max(0, io_now["read_bytes"] - prev["read_bytes"]) / (1024 * 1024) / elapsed
            write = max(0, io_now["write_bytes"] - prev["write_bytes"]) / (1024 * 1024) / elapsed
        self._prev_disk_io[device] = io_now
        return active, read, write

    def add_memory_page_sample(self, used: int, total: int, swap_used: int | None,
                               swap_total: int | None, now: float | None = None) -> None:
        """One point of the memory page's graph: RAM and swap in use, in %."""
        self._last_memory_page_sample = time.monotonic() if now is None else now
        self.series("memory:ram").append(used * 100 / total if total else 0.0)
        self.series("memory:swap").append(
            (swap_used or 0) * 100 / swap_total if swap_total else 0.0)

    def sample(self, elapsed: float, now: float | None = None) -> None:
        """One sample of the cheap series, while no performance page records them."""
        from app.system_info import disk_io_counters_per_device, list_physical_disks

        self.series("cpu").append(_clamp(psutil.cpu_percent(interval=None)))
        per_core = psutil.cpu_percent(interval=None, percpu=True)
        for index, value in enumerate(per_core):
            self.series(f"core:{index}").append(_clamp(value))
        for index, cpus in enumerate(self.ccd_groups):
            values = [per_core[cpu] for cpu in cpus if cpu < len(per_core)]
            self.series(f"ccd:{index}").append(
                _clamp(sum(values) / len(values)) if values else 0.0)

        memory = psutil.virtual_memory()
        self.series("memory").append(_clamp(memory.percent))
        now = time.monotonic() if now is None else now
        last = self._last_memory_page_sample
        # A little early is fine: the timer does not fire exactly on the second.
        if last is None or now - last >= MEMORY_PAGE_SECONDS * 0.9:
            swap = psutil.swap_memory()
            self.add_memory_page_sample(memory.total - memory.available, memory.total,
                                        swap.used, swap.total, now)

        if not self.disk_devices:
            # Started in the panel: no performance page has listed the disks yet.
            self.disk_devices = [disk["device"] for disk in list_physical_disks()]
        counters = disk_io_counters_per_device()
        for device in self.disk_devices:
            active, _read, _write = self.disk_rates(device, counters.get(device), elapsed)
            self.series(f"disk:{device}").append(active)

        net = psutil.net_io_counters()
        rates = self.network_rates(net.bytes_sent, net.bytes_recv, elapsed) if net else None
        if rates is not None:
            self.series("network:send").append(rates[0])
            self.series("network").append(rates[1])

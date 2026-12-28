"""`lintask --cpu-report`: where Lintask spends its CPU time on this computer.

Measures every data source on its own, at the rate the app reads it, then runs the
whole window offscreen and stays a few seconds on every tab. Prints a report and saves
it to ~/lintask-cpu-report.txt, to be sent along with a bug report about high CPU use.
Changes nothing: the window runs with empty settings in a temporary folder.
"""
from __future__ import annotations

import os
import platform
import resource
import subprocess
import sys
import tempfile
import time

REPORT_PATH = os.path.expanduser("~/lintask-cpu-report.txt")
TAB_SECONDS = 8.0


def _cpu_seconds() -> float:
    """CPU time of this process and of the commands it ran (nvidia-smi, ss, docker)."""
    own = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return own.ru_utime + own.ru_stime + children.ru_utime + children.ru_stime


def _measure(read, rounds: int, pause: float = 0.05) -> tuple[float, float]:
    """(ms of CPU, ms of wall time) per call of read(), after one call to warm up."""
    read()
    cpu = wall = 0.0
    for _ in range(rounds):
        time.sleep(pause)  # counters such as CPU % need time between two readings
        start_cpu, start_wall = _cpu_seconds(), time.perf_counter()
        read()
        cpu += _cpu_seconds() - start_cpu
        wall += time.perf_counter() - start_wall
    return cpu / rounds * 1000, wall / rounds * 1000


def _line(name: str, cpu_ms: float, wall_ms: float, per_second: float) -> str:
    share = cpu_ms * per_second / 10  # % of one core
    return (f"  {name:42s} {cpu_ms:7.1f} ms CPU {wall_ms:7.1f} ms wall  "
            f"x{per_second:<4g}/s = {share:5.1f} % of one core")


def _system_lines() -> list[str]:
    from app.system_info import GpuSystemMonitor, get_cpu_model_name, list_gpus
    lines = [
        f"Kernel:    {platform.release()}",
        f"Python:    {platform.python_version()}",
        f"CPU:       {get_cpu_model_name()} ({os.cpu_count()} threads)",
        f"Desktop:   {os.environ.get('XDG_CURRENT_DESKTOP', '?')} "
        f"({os.environ.get('XDG_SESSION_TYPE', '?')})",
    ]
    try:
        processes = sum(1 for name in os.listdir("/proc") if name.isdigit())
    except OSError:
        processes = 0
    lines.append(f"Processes: {processes}")
    for gpu in list_gpus():
        info = GpuSystemMonitor(gpu).poll() or {}
        lines.append(f"GPU:       {info.get('name') or '?'} ({gpu.get('backend')}, "
                     f"{info.get('driver') or '?'} {info.get('driver_version') or ''}, "
                     f"PCI {gpu.get('pci_slot') or '?'})")
    return lines


def _drm_lines() -> list[str]:
    """How many GPU clients there are and what reading their fdinfo costs: on amdgpu
    the kernel walks every buffer of a client for it."""
    from app import system_info as si
    start = time.perf_counter()
    fd_map = si._find_drm_fds()
    search_ms = (time.perf_counter() - start) * 1000
    fds = sum(len(entries) for entries in fd_map.values())
    timings = []
    for pid_str, fd_list in fd_map.items():
        for fd in fd_list:
            start_cpu = _cpu_seconds()
            start = time.perf_counter()
            content = si._read_text(f"/proc/{pid_str}/fdinfo/{fd}") or ""
            took = (time.perf_counter() - start) * 1000
            if "drm-driver:" in content:
                timings.append((took, pid_str, _cpu_seconds() - start_cpu))
    lines = [f"  search of /proc for GPU clients: {search_ms:.1f} ms, "
             f"{len(fd_map)} processes, {fds} fds, {len(timings)} with fdinfo"]
    if timings:
        total = sum(took for took, _pid, _cpu in timings)
        lines.append(f"  reading all of their fdinfo once: {total:.1f} ms")
        for took, pid_str, _cpu in sorted(timings, reverse=True)[:5]:
            try:
                with open(f"/proc/{pid_str}/comm", encoding="utf-8", errors="replace") as comm:
                    name = comm.read().strip()
            except OSError:
                name = "?"
            lines.append(f"    {took:7.2f} ms  pid {pid_str} ({name})")
    return lines


def _source_lines() -> list[str]:
    from PySide6.QtCore import QCoreApplication

    from app import system_info as si
    from app.memory_info import read_overview

    QCoreApplication.instance() or QCoreApplication([sys.argv[0]])
    lines = []

    def add(name, read, per_second, rounds=5, pause=0.05):
        try:
            cpu_ms, wall_ms = _measure(read, rounds, pause)
        except Exception as error:  # a source that fails here must not end the report
            lines.append(f"  {name:42s} failed: {error!r}")
            return
        lines.append(_line(name, cpu_ms, wall_ms, per_second))

    add("CPU/memory/disk/network (system_snapshot)", si.system_snapshot, 2)
    monitors = [si.GpuSystemMonitor(gpu) for gpu in si.list_gpus()]
    # A reading that is never reused, so that each call reads the GPU clients again.
    fresh = si.SharedDrmReading(max_age=0.0)
    add("GPU totals (performance tab)", lambda: si.poll_gpus(monitors, fresh), 2, pause=0.5)
    add("GPU per process", si.GpuMonitor().poll, 1, pause=0.5)
    add("network per process (TCP sockets)", si.ProcessNetworkSampler().poll, 1)
    worker = si.ProcessWorker()
    worker._prime()

    def process_list():
        worker._sync_process_table()
        worker._collect_rows()

    add("whole process list (processes tab)", process_list, 1, pause=0.3)
    add("sensors (sensors tab)", si.list_hardware_sensors, 1)
    add("memory overview (memory view)", read_overview, 2)
    power = si.CpuPowerMonitor()
    add("CPU power (RAPL)", power.poll_watts, 2)
    add("CCD temperatures", si.get_ccd_temperatures, 2)
    docker = si.DockerWorker()
    if docker._docker:
        add("Docker containers (Docker tab)", docker._collect_rows, 0.5, rounds=2)
    return lines


def _tab_lines() -> list[str]:
    """Runs the window offscreen in a child process and returns its per-tab lines."""
    with tempfile.TemporaryDirectory(prefix="lintask-report-") as folder:
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
                   XDG_CONFIG_HOME=os.path.join(folder, "config"),
                   XDG_STATE_HOME=os.path.join(folder, "state"),
                   XDG_CACHE_HOME=os.path.join(folder, "cache"))
        main = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "main.py")
        try:
            done = subprocess.run([sys.executable, main, "--cpu-report-tabs"], env=env,
                                  capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as error:
            return [f"  failed: {error!r}"]
        lines = [line for line in done.stdout.splitlines() if line.startswith("  ")]
        if not lines:
            lines = [f"  failed (exit {done.returncode}): {done.stderr.strip()[-500:]}"]
        return lines


def run_tabs() -> int:
    """--cpu-report-tabs: the window with every tab in turn; one line per tab."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from app.main_window import MainWindow

    app = QApplication(sys.argv)
    window = MainWindow(start_in_tray=False)
    window.resize(1280, 800)
    window.show()
    tabs = window.tabs
    state = {"index": -1, "wall": 0.0, "cpu": 0.0}

    def next_tab():
        now, cpu = time.monotonic(), _cpu_seconds()
        if state["index"] >= 0:
            share = 100 * (cpu - state["cpu"]) / (now - state["wall"])
            name = tabs.tabText(state["index"]) or str(state["index"])
            print(f"  {name:42s} {share:5.1f} % of one core", flush=True)
        state["index"] += 1
        if state["index"] >= tabs.count():
            window.close()
            app.quit()
            return
        tabs.setCurrentIndex(state["index"])
        state["wall"], state["cpu"] = time.monotonic(), _cpu_seconds()
        QTimer.singleShot(int(TAB_SECONDS * 1000), next_tab)

    QTimer.singleShot(3000, next_tab)  # let the start settle first
    app.exec()
    return 0


def run_report() -> int:
    sections = [
        ("System", _system_lines),
        ("GPU clients (DRM fdinfo)", _drm_lines),
        ("Data sources, measured one by one", _source_lines),
        (f"Whole window, {TAB_SECONDS:g} s on every tab", _tab_lines),
    ]
    out: list[str] = ["Lintask CPU report", ""]
    print(out[0], flush=True)
    for title, collect in sections:
        print(f"\n{title} ...", flush=True)
        try:
            lines = collect()
        except Exception as error:
            lines = [f"  failed: {error!r}"]
        for line in lines:
            print(line, flush=True)
        out += [title, *lines, ""]
    try:
        with open(REPORT_PATH, "w", encoding="utf-8") as report:
            report.write("\n".join(out) + "\n")
        print(f"\nSaved to {REPORT_PATH}")
    except OSError as error:
        print(f"\nCould not save the report: {error}", file=sys.stderr)
    return 0

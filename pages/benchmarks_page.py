"""Hardware benchmark page backed by established Linux benchmark tools."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.i18n import N_, format_decimal, tr
from app.system_info import StoppableWorker, WorkerStopped, list_physical_disks
from app.remote_client import RemoteBenchmarkWorker
from widgets.row_hover import enable_row_hover
from widgets.table_menu import install_table_menu

_BENCHMARKS = {
    "cpu": (N_("CPU"), "sysbench"),
    "memory": (N_("Memory"), "sysbench"),
    "gpu": (N_("GPU"), "glmark2"),
    "disk": (N_("Disk"), "fio"),
}

# glmark2 draws through X11 even off-screen, so it can't run on a server without a
# display. vkmark has a headless mode that renders on the GPU with Vulkan alone.
GPU_TOOLS = ("glmark2", "vkmark")
# vkmark's default set of 13 scenes takes about 10 s each.
VKMARK_TIMEOUT = 300


def has_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def gpu_tools() -> list[str]:
    """The GPU benchmarks that can run here, best first."""
    return [tool for tool in (GPU_TOOLS if has_display() else GPU_TOOLS[1:])
            if shutil.which(tool)]


def _last_line(output: str) -> str:
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


# CrystalDiskMark's default profile: name, block size, queue depth (one thread each).
# All reads run first, then all writes, as CrystalDiskMark does with "All".
DISK_TESTS = (
    ("SEQ1M Q8T1", "1M", 8, False),
    ("SEQ1M Q1T1", "1M", 1, False),
    ("RND4K Q32T1", "4k", 32, True),
    ("RND4K Q1T1", "4k", 1, True),
)
DISK_SIZES_MIB = (256, 512, 1024, 2048, 4096)
DEFAULT_DISK_SIZE_MIB = 1024
# Like CrystalDiskMark: every test runs this often for DISK_SECONDS_PER_RUN, the best run counts.
DEFAULT_DISK_RUNS = 5
MAX_DISK_RUNS = 9
DISK_SECONDS_PER_RUN = 5
# The slowest disk the timeouts allow for (an old USB stick), in MB/s.
_SLOWEST_DISK_MB_S = 5


def format_size_mib(size_mib: int) -> str:
    return f"{size_mib // 1024} GiB" if size_mib % 1024 == 0 else f"{size_mib} MiB"


def format_mb_s(bytes_per_second: float) -> str:
    return f"{format_decimal(bytes_per_second / 1e6, 2)} MB/s"


def disk_test_label(name: str, write: bool) -> str:
    return tr("{test} Write", test=name) if write else tr("{test} Read", test=name)


def parse_fio_json(output: str) -> dict:
    """The first job of fio's JSON output. Some fio versions print warnings before it."""
    start = output.find("{")
    if start < 0:
        raise ValueError(tr("fio returned no result"))
    job = json.loads(output[start:])["jobs"][0]
    if job.get("error"):
        raise ValueError(tr("fio failed with error {code}", code=job["error"]))
    return job


def supports_direct_io(path: str) -> bool:
    """Whether the file system takes O_DIRECT, i.e. fio can bypass the page cache.
    Without it the test would partly measure RAM."""
    flag = getattr(os, "O_DIRECT", 0)
    if not flag:
        return False
    try:
        descriptor = os.open(path, os.O_RDONLY | flag)
    except OSError:
        return False
    os.close(descriptor)
    return True


def _writable_dir_on(mountpoint: str) -> str:
    """A directory the user may write to on the same filesystem as `mountpoint`.

    Mount points like "/" or "/boot/efi" usually belong to root, so the test file
    goes into e.g. ~/.cache or /var/tmp on that disk instead. /tmp only counts if it
    really is on that disk (it is often a RAM disk, which would measure memory)."""
    try:
        device = os.stat(mountpoint).st_dev
    except OSError as error:
        raise ValueError(tr("Target not reachable: {mountpoint}", mountpoint=mountpoint)) from error
    home = os.path.expanduser("~")
    candidates = [mountpoint, os.environ.get("XDG_CACHE_HOME") or os.path.join(home, ".cache"),
                  home, "/var/tmp", "/tmp"]
    for candidate in candidates:
        try:
            if os.stat(candidate).st_dev == device and os.access(candidate, os.W_OK):
                return candidate
        except OSError:
            continue
    raise ValueError(tr("No write permission on {mountpoint} - please choose another target", mountpoint=mountpoint))


class BenchmarkWorker(StoppableWorker):
    resultReady = Signal(str, str, str)
    finished = Signal()

    def __init__(self, benchmarks: list[str], cpu_threads: int, cpu_seconds: int,
                 cpu_max_prime: int, disk_directory: str | None, parent=None, *,
                 disk_size_mib: int = DEFAULT_DISK_SIZE_MIB, disk_runs: int = DEFAULT_DISK_RUNS):
        super().__init__(parent)
        self._benchmarks = benchmarks
        self._cpu_threads = cpu_threads
        self._cpu_seconds = cpu_seconds
        self._cpu_max_prime = cpu_max_prime
        self._disk_directory = disk_directory
        self._disk_size_mib = disk_size_mib
        self._disk_runs = disk_runs
        # Finished rows of the disk test, for the server that has nobody listening to
        # resultReady: (area, result, details).
        self.disk_rows: list[tuple[str, str, str]] = []

    @staticmethod
    def missing_tool(benchmark: str) -> str | None:
        """The program `benchmark` needs if it is not installed, otherwise None."""
        if benchmark == "gpu":
            if gpu_tools():
                return None
            # Without a display only vkmark helps, so that is the one to install.
            return GPU_TOOLS[0] if has_display() else GPU_TOOLS[1]
        command = _BENCHMARKS[benchmark][1]
        return None if shutil.which(command) else command

    def run(self) -> None:
        for benchmark in self._benchmarks:
            if self._stop_event.is_set():
                return
            label = tr(_BENCHMARKS[benchmark][0])
            command = self.missing_tool(benchmark)
            if command:
                self.resultReady.emit(label, tr("Not available"), tr("{command} is not installed", command=command))
                continue
            self.resultReady.emit(label, tr("Running"), "")
            try:
                result, details = getattr(self, f"_run_{benchmark}")()
                self.resultReady.emit(label, result, details)
            except WorkerStopped:
                return
            except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
                self.resultReady.emit(label, tr("Failed"), str(error))
        self.finished.emit()

    def _run_cpu(self) -> tuple[str, str]:
        output = self._run_command(
            [
                "sysbench", "cpu", f"--threads={self._cpu_threads}",
                f"--cpu-max-prime={self._cpu_max_prime}", "--time=" + str(self._cpu_seconds),
                "run",
            ], timeout=self._cpu_seconds + 30, check=True,
        ).stdout
        match = re.search(r"events per second:\s+([\d.]+)", output)
        if not match:
            raise ValueError(tr("Could not read the CPU result"))
        return (tr("{value} events/s", value=format_decimal(float(match.group(1)))),
            tr("sysbench CPU, {threads} threads, {seconds} s, primes up to {prime}",
               threads=self._cpu_threads, seconds=self._cpu_seconds,
               prime=f"{self._cpu_max_prime:,}"))

    def _run_memory(self) -> tuple[str, str]:
        output = self._run_command(
            ["sysbench", "memory", "--memory-block-size=1M", "--memory-total-size=1G", "run"],
            timeout=60, check=True,
        ).stdout
        match = re.search(r"\(([\d.]+) MiB/sec\)", output)
        if not match:
            raise ValueError(tr("Could not read the RAM result"))
        return f"{float(match.group(1)):.0f} MiB/s", tr("sysbench memory, 1 GiB")

    def _run_gpu(self) -> tuple[str, str]:
        """glmark2 where there is a display, otherwise (or if it fails) vkmark."""
        error = ValueError(tr("{command} is not installed", command=GPU_TOOLS[1]))
        for tool in gpu_tools():
            try:
                return getattr(self, f"_run_{tool}")()
            except WorkerStopped:
                raise
            except (OSError, subprocess.SubprocessError, ValueError) as failure:
                error = failure
        raise error

    def _run_glmark2(self) -> tuple[str, str]:
        completed = self._run_command(
            ["glmark2", "--off-screen", "--benchmark", "refract"], timeout=40)
        match = re.search(r"glmark2 Score:\s*(\d+)", completed.stdout)
        if not match:
            # glmark2 ends with exit code 0 even when it can't draw at all.
            raise ValueError(_last_line(completed.stderr) or _last_line(completed.stdout)
                             or tr("Could not read the GPU result"))
        return tr("Score {score}", score=match.group(1)), tr("glmark2 offscreen, Refract scene")

    def _run_vkmark(self) -> tuple[str, str]:
        completed = self._run_command(["vkmark", "--winsys", "headless"], timeout=VKMARK_TIMEOUT)
        match = re.search(r"vkmark Score:\s*(\d+)", completed.stdout)
        if not match:
            raise ValueError(_last_line(completed.stderr) or _last_line(completed.stdout)
                             or tr("Could not read the GPU result"))
        # Shows whether it ran on the graphics card and not on a software renderer.
        device = re.search(r"Device Name:\s*(.+)", completed.stdout)
        details = tr("vkmark headless (Vulkan), all scenes")
        if device:
            details += f", {device.group(1).strip()}"
        return tr("Score {score}", score=match.group(1)), details

    def _run_disk(self) -> tuple[str, str]:
        """CrystalDiskMark's default test set with fio: every test runs `disk_runs` times
        on one test file with direct I/O, and the best run counts. Speeds are in MB/s
        (10^6 bytes) like in CrystalDiskMark, so the numbers can be compared directly."""
        if not self._disk_directory:
            raise ValueError(tr("No mounted disk target selected"))
        work_dir = _writable_dir_on(self._disk_directory)
        size = format_size_mib(self._disk_size_mib)
        # The test file plus a margin, so the test can never fill the disk up.
        if shutil.disk_usage(work_dir).free < (self._disk_size_mib + 512) * 1024 ** 2:
            raise ValueError(tr("Not enough free space on {directory} for the {size} test file",
                                directory=self._disk_directory, size=size))
        label = tr(_BENCHMARKS["disk"][0])
        engine = self._fio_engine()
        size_mb = self._disk_size_mib * 1.048576
        speeds = {}
        with tempfile.TemporaryDirectory(prefix="lintask-benchmark-", dir=work_dir) as temp_dir:
            path = os.path.join(temp_dir, "test.dat")
            open(path, "wb").close()
            direct = supports_direct_io(path)
            self.resultReady.emit(label, tr("Running"), tr("Writing the {size} test file", size=size))
            # Real data instead of a sparse file: reading unwritten blocks never reaches the disk.
            self._fio(path, "write", "1M", 8, engine, direct,
                      timeout=60 + size_mb / _SLOWEST_DISK_MB_S)
            self.resultReady.emit(label, tr("Running"), tr("Testing with a {size} file", size=size))
            for write in (False, True):
                for name, block_size, depth, random in DISK_TESTS:
                    area = disk_test_label(name, write)
                    rw = ("rand" if random else "") + ("write" if write else "read")
                    try:
                        best = self._best_run(area, path, rw, block_size, depth, engine, direct,
                                              size_mb)
                    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
                        self.resultReady.emit(area, tr("Failed"), str(error))
                        raise
                    speeds[(name, write)] = best["bw_bytes"]
                    row = (area, format_mb_s(best["bw_bytes"]),
                           tr("{iops} IOPS, {latency} µs average latency",
                              iops=format_decimal(best["iops"], 0),
                              latency=format_decimal(best["lat_ns"]["mean"] / 1000, 2)))
                    self.disk_rows.append(row)
                    self.resultReady.emit(*row)
        sequential = DISK_TESTS[0][0]
        io_mode = tr("direct I/O") if direct else tr("cached I/O, the file system has no direct I/O")
        return (tr("{read} / {write} MB/s",
                   read=format_decimal(speeds[(sequential, False)] / 1e6, 2),
                   write=format_decimal(speeds[(sequential, True)] / 1e6, 2)),
                tr("{test} read / write. fio ({engine}, {io_mode}), {size} test file on "
                   "{directory}, best of {runs} × {seconds} s per test",
                   test=sequential, engine=engine, io_mode=io_mode, size=size,
                   directory=self._disk_directory, runs=self._disk_runs,
                   seconds=DISK_SECONDS_PER_RUN))

    def _best_run(self, area: str, path: str, rw: str, block_size: str, depth: int,
                  engine: str, direct: bool, size_mb: float) -> dict:
        # Without direct I/O the final fsync of a write test may take a while.
        timeout = DISK_SECONDS_PER_RUN + 60 + (0 if direct else size_mb / _SLOWEST_DISK_MB_S)
        best = None
        for run in range(1, self._disk_runs + 1):
            self.resultReady.emit(area, tr("Running"),
                                  tr("Run {run} of {runs}", run=run, runs=self._disk_runs))
            result = self._fio(path, rw, block_size, depth, engine, direct,
                               seconds=DISK_SECONDS_PER_RUN, timeout=timeout)
            if best is None or result["bw_bytes"] > best["bw_bytes"]:
                best = result
        return best

    def _fio_engine(self) -> str:
        """libaio, as KDiskMark uses it; psync only if fio has no asynchronous engine
        (then every queue depth behaves like Q1)."""
        engines = set(self._run_command(["fio", "--enghelp"], timeout=15).stdout.split())
        return next((engine for engine in ("libaio", "io_uring") if engine in engines), "psync")

    def _fio(self, path: str, rw: str, block_size: str, depth: int, engine: str,
             direct: bool, *, timeout: float, seconds: int | None = None) -> dict:
        """One fio job on `path`; returns the read or write part of its JSON result."""
        writes = "write" in rw
        command = [
            "fio", "--name=lintask", f"--filename={path}", f"--size={self._disk_size_mib}M",
            f"--rw={rw}", f"--bs={block_size}", f"--iodepth={depth}", "--numjobs=1",
            f"--ioengine={engine}", f"--direct={int(direct)}", "--norandommap",
            "--randrepeat=0", "--output-format=json",
        ]
        if seconds:
            command += ["--time_based", f"--runtime={seconds}"]
        if writes and not direct:
            # Count until the data is on the disk, not just in the page cache.
            command.append("--end_fsync=1")
        completed = self._run_command(command, timeout=timeout)
        if completed.returncode:
            lines = (completed.stderr or "").strip().splitlines()
            raise ValueError(lines[-1] if lines else
                             tr("fio failed with exit code {code}", code=completed.returncode))
        return parse_fio_json(completed.stdout)["write" if writes else "read"]


class BenchmarksPage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.worker: BenchmarkWorker | None = None
        self._remote_config = None

        self.checkboxes = {}
        # Two rows (tests, then options) so the page fits a narrow window.
        controls = QHBoxLayout()
        for key, (label, _) in _BENCHMARKS.items():
            checkbox = QCheckBox(tr(label))
            checkbox.setChecked(True)
            self.checkboxes[key] = checkbox
            controls.addWidget(checkbox)
        controls.addStretch(1)
        options = QHBoxLayout()
        self.cpu_threads = QSpinBox()
        self.cpu_threads.setRange(1, os.cpu_count() or 1)
        self.cpu_threads.setValue(os.cpu_count() or 1)
        self.cpu_threads.setSuffix(tr(" CPU threads"))
        options.addWidget(self.cpu_threads)
        self.cpu_seconds = QSpinBox()
        self.cpu_seconds.setRange(5, 300)
        self.cpu_seconds.setValue(30)
        self.cpu_seconds.setSuffix(tr(" s CPU test"))
        options.addWidget(self.cpu_seconds)
        self.cpu_max_prime = QSpinBox()
        self.cpu_max_prime.setRange(10_000, 10_000_000)
        self.cpu_max_prime.setSingleStep(100_000)
        self.cpu_max_prime.setValue(1_000_000)
        self.cpu_max_prime.setSuffix(tr(" prime limit"))
        options.addWidget(self.cpu_max_prime)
        options.addStretch(1)
        disk_options = QHBoxLayout()
        self.disk_target = QComboBox()
        # Long mount paths would otherwise set the page's minimum width.
        self.disk_target.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.disk_target.setMinimumContentsLength(20)
        self._populate_disk_targets()
        disk_options.addWidget(self.disk_target, 1)
        self.disk_size = QComboBox()
        for size_mib in DISK_SIZES_MIB:
            self.disk_size.addItem(tr("{size} test file", size=format_size_mib(size_mib)), size_mib)
        self.disk_size.setCurrentIndex(DISK_SIZES_MIB.index(DEFAULT_DISK_SIZE_MIB))
        disk_options.addWidget(self.disk_size)
        self.disk_runs = QSpinBox()
        self.disk_runs.setRange(1, MAX_DISK_RUNS)
        self.disk_runs.setValue(DEFAULT_DISK_RUNS)
        self.disk_runs.setPrefix(tr("Disk runs: "))
        self.disk_runs.setToolTip(tr(
            "Like CrystalDiskMark, every disk test runs this often for {seconds} s; "
            "the best run counts.", seconds=DISK_SECONDS_PER_RUN))
        disk_options.addWidget(self.disk_runs)
        self.start_button = QPushButton(tr("Start selected"))
        self.start_button.clicked.connect(self.start_selected)
        disk_options.addWidget(self.start_button)

        self.status = QLabel(tr("Ready"))
        self.status.setObjectName("detailInfo")
        self.results = QTableWidget(0, 3)
        enable_row_hover(self.results)
        self.results.setHorizontalHeaderLabels([tr("Area"), tr("Result"), tr("Test")])
        self.results.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.results.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.results.verticalHeader().setVisible(False)
        self.results.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.results.setColumnWidth(0, 200)
        self.results.setColumnWidth(1, 200)
        install_table_menu(self.results, (self.start_button,))

        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addLayout(options)
        layout.addLayout(disk_options)
        layout.addWidget(self.status)
        layout.addWidget(self.results)

    def start_selected(self) -> None:
        selected = [key for key, checkbox in self.checkboxes.items() if checkbox.isChecked()]
        if not selected:
            QMessageBox.information(self, tr("Benchmarks"), tr("Please select at least one test."))
            return
        self.results.setRowCount(0)
        self.start_button.setEnabled(False)
        self.status.setText(tr("Benchmark running. The interface stays usable."))
        if self._remote_config:
            host, port, token = self._remote_config
            self.worker = RemoteBenchmarkWorker(
                host, port, token, selected, self.cpu_threads.value(),
                self.cpu_seconds.value(), self.cpu_max_prime.value(),
                None, self, disk_size_mib=self.disk_size.currentData(),
                disk_runs=self.disk_runs.value(),
            )
            self.worker.resultReady.connect(self._add_result)
            self.worker.finished.connect(self._on_finished)
            self.worker.start()
            return
        self.worker = BenchmarkWorker(
            selected, self.cpu_threads.value(), self.cpu_seconds.value(),
            self.cpu_max_prime.value(), self.disk_target.currentData(), self,
            disk_size_mib=self.disk_size.currentData(), disk_runs=self.disk_runs.value(),
        )
        self.worker.resultReady.connect(self._add_result)
        self.worker.finished.connect(self._on_finished)
        self.worker.start()

    def set_remote_connection(self, enabled: bool, host: str, port: int, token: str) -> None:
        self._remote_config = (host, port, token) if enabled else None
        self.status.setText(tr("Remote benchmark active") if enabled else tr("Local benchmarks active"))

    def _add_result(self, area: str, result: str, details: str) -> None:
        # One row per test: the "Running" row is replaced by the result.
        row = next((r for r in range(self.results.rowCount())
                    if self.results.item(r, 0).text() == area
                    and self.results.item(r, 1).text() == tr("Running")), None)
        if row is None:
            row = self.results.rowCount()
            self.results.insertRow(row)
        for column, value in enumerate((area, result, details)):
            self.results.setItem(row, column, QTableWidgetItem(value))

    def _on_finished(self) -> None:
        self.status.setText(tr("Benchmark finished"))
        self.start_button.setEnabled(True)

    def _populate_disk_targets(self) -> None:
        self.disk_target.addItem(tr("Select disk target"), None)
        for disk in list_physical_disks():
            for mountpoint in disk["mountpoints"]:
                label = f"{disk['model']} ({disk['device']}) - {mountpoint}"
                self.disk_target.addItem(label, mountpoint)
        # The system disk, otherwise the first one: a disk test with no target only fails.
        index = self.disk_target.findData("/")
        self.disk_target.setCurrentIndex(index if index > 0 else min(1, self.disk_target.count() - 1))

    def shutdown(self) -> None:
        if self.worker is not None:
            self.worker.resultReady.disconnect(self._add_result)
            self.worker.finished.disconnect(self._on_finished)
            self.worker.stop()
            self.worker.deleteLater()
            self.worker = None
"""Virtual machines and LXC containers of a Proxmox VE host, for the VMs tab.

The list comes from `pvesh get /cluster/resources` (what the Proxmox web interface shows).
pvestatd refreshes those numbers only every ~10 s, so CPU % is measured from the guest's
cgroup instead, like the Processes tab measures processes. GPU use is found by matching the
cgroup of every process that uses a GPU on the host (an LXC sharing the host's card, or a
VM rendering through VirGL). Which card a guest has comes from its configuration: the
/dev/nvidiaN and /dev/dri devices handed into a container, the hostpci entries of a VM. A
card passed through to a VM is driven by the guest; the host only knows which card that
is, not how busy it is.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, fields

from PySide6.QtCore import Signal

from app.i18n import N_
from app.system_info import GpuMonitor, StoppableWorker, WorkerStopped, _lspci_gpu_name


@dataclass
class VmRow:
    vmid: int
    name: str
    kind: str  # "qemu" (virtual machine) or "lxc" (container)
    status: str  # as Proxmox words it: "running", "stopped", "paused", ...
    running: bool
    cpu_percent: float  # of the guest's own cores, as in the Proxmox web interface
    cores: int
    memory_mb: float
    memory_max_mb: float
    memory_percent: float
    uptime_seconds: int
    passthrough_gpu: str = ""  # name of a graphics card passed through to the VM
    gpu: str = ""  # the guest's graphics cards: passed through, or shared with the host
    gpu_percent: float | None = None  # None: no GPU readout (or the card is passed through)
    gpu_vram_mb: float | None = None


_VM_ROW_FIELDS = {field.name for field in fields(VmRow)}


def vm_row_from_dict(data: dict) -> VmRow:
    """A row sent by a server; fields a newer server adds are left out."""
    return VmRow(**{key: value for key, value in data.items() if key in _VM_ROW_FIELDS})


_PVESH = shutil.which("pvesh") or ("/usr/bin/pvesh" if os.path.exists("/usr/bin/pvesh") else None)
# pvesh starts a Perl interpreter that takes about half a second of CPU, and pvestatd
# updates what it reports only every ~10 s anyway. The CPU of running guests comes from
# their cgroups on every poll.
_RESOURCES_MAX_AGE = 10.0
_RETRY_SECONDS = 5.0
_CGROUP_ROOT = "/sys/fs/cgroup"
_QEMU_CONFIG_DIR = "/etc/pve/qemu-server"
_LXC_CONFIG_DIR = "/etc/pve/lxc"
_NVIDIA_PROC_GPUS = "/proc/driver/nvidia/gpus"
_DRM_CLASS = "/sys/class/drm"
_GPU_DEVICE_RE = re.compile(r"/dev/(?:nvidia\d+|dri(?:/(?:card|renderD)\d+)?)")
_PCI_MAPPING_FILE = "/etc/pve/mapping/pci.cfg"
_PCI_DEVICES = "/sys/bus/pci/devices"
_GUEST_CGROUP_RE = re.compile(r"^/(?:lxc/(\d+)(?:/|$)|qemu\.slice/(\d+)\.scope(?:/|$))")


def proxmox_available() -> bool:
    return _PVESH is not None


def _guest_cgroup(kind: str, vmid: int) -> str:
    if kind == "lxc":
        return f"{_CGROUP_ROOT}/lxc/{vmid}"
    return f"{_CGROUP_ROOT}/qemu.slice/{vmid}.scope"


def _cgroup_cpu_usec(path: str) -> int | None:
    try:
        with open(f"{path}/cpu.stat") as stat:
            for line in stat:
                if line.startswith("usage_usec "):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def guest_of_pid(pid: int) -> int | None:
    """VMID of the guest a host process belongs to, from its cgroup (v2)."""
    try:
        with open(f"/proc/{pid}/cgroup") as cgroup:
            for line in cgroup:
                if line.startswith("0::"):
                    match = _GUEST_CGROUP_RE.match(line[3:].strip())
                    if match:
                        return int(match.group(1) or match.group(2))
    except (OSError, ValueError):
        pass
    return None


def _first_config_section(text: str) -> list[str]:
    """Lines of the current configuration; snapshots and pending changes follow in [sections]."""
    lines = []
    for line in text.splitlines():
        if line.startswith("["):
            break
        lines.append(line)
    return lines


def parse_hostpci(config_text: str) -> list[str]:
    """The `hostpciN:` values of a VM configuration ("0000:01:00,pcie=1", "mapping=gpu", ...)."""
    values = []
    for line in _first_config_section(config_text):
        key, _, value = line.partition(":")
        if re.fullmatch(r"hostpci\d+", key.strip()):
            values.append(value.strip())
    return values


def parse_lxc_gpu_devices(config_text: str) -> list[str]:
    """GPU device nodes handed into a container: `devN: /dev/nvidia0,mode=0666` (also
    `path=...`) and `lxc.mount.entry: /dev/dri dev/dri none bind,...`."""
    paths = []
    for line in _first_config_section(config_text):
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if re.fullmatch(r"dev\d+", key):
            path = value.split(",")[0].strip().removeprefix("path=")
        elif key == "lxc.mount.entry" and value:
            path = value.split()[0]
        else:
            continue
        path = path.rstrip("/")
        if _GPU_DEVICE_RE.fullmatch(path) and path not in paths:
            paths.append(path)
    return paths


def _nvidia_addresses_by_minor() -> dict[int, str]:
    """{N of /dev/nvidiaN: PCI address} from the NVIDIA driver's /proc files."""
    addresses = {}
    try:
        entries = os.listdir(_NVIDIA_PROC_GPUS)
    except OSError:
        return addresses
    for address in entries:
        try:
            with open(f"{_NVIDIA_PROC_GPUS}/{address}/information") as info:
                for line in info:
                    if line.startswith("Device Minor:"):
                        addresses[int(line.split(":", 1)[1])] = address.lower()
        except (OSError, ValueError):
            continue
    return addresses


def _drm_address(node: str) -> str | None:
    """PCI address behind /sys/class/drm/card0 or renderD128."""
    try:
        return os.path.basename(os.path.realpath(f"{_DRM_CLASS}/{node}/device")).lower() or None
    except OSError:
        return None


def _drm_card_addresses() -> list[str]:
    try:
        nodes = sorted(node for node in os.listdir(_DRM_CLASS) if re.fullmatch(r"card\d+", node))
    except OSError:
        return []
    return [address for address in map(_drm_address, nodes) if address]


def gpu_addresses_of_devices(paths: list[str]) -> list[str]:
    """PCI addresses of the cards behind /dev/nvidiaN and /dev/dri device nodes."""
    nvidia = None
    addresses = []
    for path in paths:
        if path.startswith("/dev/nvidia"):
            if nvidia is None:
                nvidia = _nvidia_addresses_by_minor()
            found = [nvidia.get(int(path[len("/dev/nvidia"):]))]
        elif path == "/dev/dri":
            found = _drm_card_addresses()
        else:
            found = [_drm_address(path.rsplit("/", 1)[1])]
        for address in found:
            if address and address not in addresses:
                addresses.append(address)
    return addresses


def parse_pci_mappings(text: str, node: str) -> dict[str, list[str]]:
    """{mapping name: PCI paths on this node} from /etc/pve/mapping/pci.cfg."""
    mappings: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("pci:"):
            current = line.split(":", 1)[1].strip()
            mappings[current] = []
        elif current and line.strip().startswith("map "):
            options = dict(part.split("=", 1) for part in line.strip()[4:].split(",") if "=" in part)
            if options.get("node", node) == node and options.get("path"):
                mappings[current].append(options["path"])
    return mappings


def _pci_addresses(device_id: str) -> list[str]:
    """Full sysfs addresses for "01:00", "0000:01:00" (all functions) or "01:00.0"."""
    device_id = device_id.strip().lower()
    if device_id.count(":") == 1:
        device_id = f"0000:{device_id}"
    if "." in device_id:
        return [device_id]
    try:
        return sorted(entry for entry in os.listdir(_PCI_DEVICES) if entry.startswith(f"{device_id}."))
    except OSError:
        return [f"{device_id}.0"]


def _is_display_device(address: str) -> bool:
    try:
        with open(f"{_PCI_DEVICES}/{address}/class") as device_class:
            return device_class.read().strip().startswith("0x03")
    except OSError:
        return False


class VmWorker(StoppableWorker):
    """Polls the guests of the local Proxmox node in a background thread. Emits
    `unavailable` once and stops where Proxmox is missing; when pvesh fails (no root,
    cluster file system not mounted) it reports that and keeps trying."""

    rowsReady = Signal(list)
    unavailable = Signal(str)

    def __init__(self, interval: float = 2.0, parent=None):
        super().__init__(parent)
        self._interval = interval
        self._pvesh = _PVESH
        self._node = socket.gethostname().split(".")[0]
        self._gpu_monitor = GpuMonitor()
        self._resources: list[dict] = []
        self._resources_time = 0.0
        self._cpu_samples: dict[int, tuple[float, int]] = {}
        self._gpu_cache: dict[int, tuple[tuple[str, float], tuple[str, bool]]] = {}
        self._gpu_names: dict[str, str] = {}

    def available(self) -> bool:
        return self._pvesh is not None

    def run(self) -> None:
        if not self._pvesh:
            self.unavailable.emit(N_("Proxmox VE was not found on this computer."))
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
                    self._wait_turn(max(_RETRY_SECONDS, self._interval))
                    continue
                self.rowsReady.emit(rows)
                self._wait_turn(max(0.1, self._interval))
        except WorkerStopped:
            pass

    def _load_resources(self) -> str:
        """Refreshes the cached guest list; returns an error text, "" on success."""
        if self._resources_time and time.monotonic() - self._resources_time < _RESOURCES_MAX_AGE:
            return ""
        try:
            out = self._run_command(
                [self._pvesh, "get", "/cluster/resources", "--type", "vm", "--output-format", "json"],
                timeout=10, stderr=subprocess.STDOUT, check=True,
            ).stdout
            resources = json.loads(out)
        except subprocess.CalledProcessError as exc:
            return (exc.output or str(exc)).strip()
        except (subprocess.TimeoutExpired, OSError) as exc:
            return str(exc)
        except ValueError:
            return N_("Proxmox returned a guest list that could not be read.")
        if not isinstance(resources, list):
            return N_("Proxmox returned a guest list that could not be read.")
        resources = [entry for entry in resources if isinstance(entry, dict)
                     and entry.get("type") in ("qemu", "lxc") and not entry.get("template")]
        # The guests of this node: only theirs can be measured here. A host whose name does
        # not match any node (renamed after the install) still shows everything.
        local = [entry for entry in resources if entry.get("node") == self._node]
        self._resources = local if local or not resources else resources
        self._resources_time = time.monotonic()
        return ""

    def _collect_rows(self) -> tuple[list[VmRow], str]:
        if not self._pvesh:
            return [], N_("Proxmox VE was not found on this computer.")
        error = self._load_resources()
        if error:
            return [], error

        has_gpu_backend = self._gpu_monitor.available()
        gpu_by_guest: dict[int, list[float]] = {}
        if has_gpu_backend:
            for pid, info in self._gpu_monitor.poll().items():
                vmid = guest_of_pid(pid)
                if vmid is not None:
                    totals = gpu_by_guest.setdefault(vmid, [0.0, 0.0])
                    totals[0] += info.get("gpu_percent", 0.0)
                    totals[1] += info.get("vram_mb", 0.0)

        now = time.monotonic()
        rows = []
        seen = set()
        for entry in self._resources:
            try:
                vmid = int(entry.get("vmid"))
            except (TypeError, ValueError):
                continue
            seen.add(vmid)
            kind = entry.get("type", "qemu")
            status = str(entry.get("status") or "unknown")
            running = status == "running"
            cores = int(entry.get("maxcpu") or 0)
            memory_max_mb = float(entry.get("maxmem") or 0) / (1024 * 1024)
            memory_mb = float(entry.get("mem") or 0) / (1024 * 1024) if running else 0.0
            cpu_percent = self._cpu_percent(vmid, kind, cores, now) if running else None
            if cpu_percent is None:
                cpu_percent = float(entry.get("cpu") or 0) * 100 if running else 0.0
            gpu_name, passed_through = self._guest_gpus(vmid, kind)
            gpu_percent = gpu_vram_mb = None
            if running and has_gpu_backend and not passed_through:
                gpu_percent, gpu_vram_mb = gpu_by_guest.get(vmid, [0.0, 0.0])
                gpu_percent = min(gpu_percent, 100.0)
                if not gpu_name and (gpu_percent or gpu_vram_mb):
                    # A privileged container that sees all devices: on a host with one
                    # card it can only be that one.
                    gpu_name = self._host_gpu_name()
            rows.append(VmRow(
                vmid=vmid,
                name=str(entry.get("name") or vmid),
                kind=kind,
                status=status,
                running=running,
                cpu_percent=min(max(cpu_percent, 0.0), 100.0),
                cores=cores,
                memory_mb=memory_mb,
                memory_max_mb=memory_max_mb,
                memory_percent=memory_mb / memory_max_mb * 100 if memory_max_mb else 0.0,
                uptime_seconds=int(entry.get("uptime") or 0) if running else 0,
                passthrough_gpu=gpu_name if passed_through else "",
                gpu=gpu_name,
                gpu_percent=gpu_percent,
                gpu_vram_mb=gpu_vram_mb,
            ))
        self._cpu_samples = {vmid: sample for vmid, sample in self._cpu_samples.items()
                             if vmid in seen}
        rows.sort(key=lambda row: row.vmid)
        return rows, ""

    def _cpu_percent(self, vmid: int, kind: str, cores: int, now: float) -> float | None:
        """Share of the guest's cores used since the last poll; None before a second sample."""
        usage = _cgroup_cpu_usec(_guest_cgroup(kind, vmid))
        if usage is None:
            self._cpu_samples.pop(vmid, None)
            return None
        previous = self._cpu_samples.get(vmid)
        self._cpu_samples[vmid] = (now, usage)
        if previous is None or cores <= 0:
            return None
        elapsed_usec = (now - previous[0]) * 1_000_000
        if elapsed_usec <= 0 or usage < previous[1]:
            return None
        return (usage - previous[1]) / (elapsed_usec * cores) * 100

    def _guest_gpus(self, vmid: int, kind: str) -> tuple[str, bool]:
        """(names of the guest's graphics cards, whether they are passed through), from its
        configuration; ("", False) when it has none."""
        directory = _LXC_CONFIG_DIR if kind == "lxc" else _QEMU_CONFIG_DIR
        path = f"{directory}/{vmid}.conf"
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            return "", False
        cached = self._gpu_cache.get(vmid)
        if cached and cached[0] == (kind, mtime):
            return cached[1]
        try:
            with open(path, encoding="utf-8", errors="replace") as config:
                text = config.read()
        except OSError:
            text = ""
        if kind == "lxc":
            addresses = gpu_addresses_of_devices(parse_lxc_gpu_devices(text))
            passed_through = False
        else:
            addresses = [address for address in self._hostpci_addresses(parse_hostpci(text))
                         if _is_display_device(address)]
            passed_through = bool(addresses)
        names = []
        for address in addresses:
            name = self._gpu_name(address)
            if name not in names:
                names.append(name)
        result = (", ".join(names), passed_through)
        self._gpu_cache[vmid] = ((kind, mtime), result)
        return result

    def _hostpci_addresses(self, values: list[str]) -> list[str]:
        addresses = []
        mappings = None
        for value in values:
            first = value.split(",")[0].strip()
            if first.startswith("mapping="):
                if mappings is None:
                    try:
                        with open(_PCI_MAPPING_FILE, encoding="utf-8", errors="replace") as cfg:
                            mappings = parse_pci_mappings(cfg.read(), self._node)
                    except OSError:
                        mappings = {}
                device_ids = mappings.get(first[len("mapping="):], [])
            else:
                device_ids = first.removeprefix("host=").split(";")
            for device_id in device_ids:
                addresses.extend(_pci_addresses(device_id))
        return addresses

    def _host_gpu_name(self) -> str:
        """The host's only graphics card, "" when it has none or several."""
        addresses = set(_nvidia_addresses_by_minor().values()) | set(_drm_card_addresses())
        return self._gpu_name(addresses.pop()) if len(addresses) == 1 else ""

    def _gpu_name(self, address: str) -> str:
        if address not in self._gpu_names:
            self._gpu_names[address] = _lspci_gpu_name(address) or address
        return self._gpu_names[address]

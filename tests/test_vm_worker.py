"""The VMs tab: what pvesh lists, CPU from the guests' cgroups, GPU use by cgroup, cards
passed through with hostpci, and the tab that only shows on a Proxmox host."""
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import vm_info  # noqa: E402
from app.settings import Settings  # noqa: E402
from app.vm_info import (  # noqa: E402
    VmWorker,
    guest_of_pid,
    parse_hostpci,
    parse_lxc_gpu_devices,
    parse_pci_mappings,
    vm_row_from_dict,
)

GIB = 1024 ** 3
RESOURCES = [
    {"id": "lxc/100", "vmid": 100, "type": "lxc", "name": "satis-server", "node": "pve",
     "status": "running", "cpu": 0.02, "maxcpu": 16, "mem": 6 * GIB, "maxmem": 24 * GIB,
     "uptime": 90061, "template": 0},
    {"id": "qemu/101", "vmid": 101, "type": "qemu", "name": "minecraft", "node": "pve",
     "status": "running", "cpu": 0.5, "maxcpu": 8, "mem": 2 * GIB, "maxmem": 16 * GIB,
     "uptime": 600, "template": 0},
    {"id": "qemu/102", "vmid": 102, "type": "qemu", "name": "backup", "node": "pve",
     "status": "stopped", "cpu": 0, "maxcpu": 2, "mem": 0, "maxmem": 2 * GIB,
     "uptime": 0, "template": 0},
    {"id": "qemu/900", "vmid": 900, "type": "qemu", "name": "template", "node": "pve",
     "status": "stopped", "maxcpu": 2, "maxmem": GIB, "template": 1},
    {"id": "qemu/200", "vmid": 200, "type": "qemu", "name": "elsewhere", "node": "pve2",
     "status": "running", "maxcpu": 2, "maxmem": GIB, "template": 0},
    {"id": "storage/pve/local", "type": "storage", "node": "pve"},
]


def make_worker(output=None, gpu=None):
    worker = VmWorker()
    worker._pvesh = "pvesh"
    worker._node = "pve"
    output = json.dumps(RESOURCES) if output is None else output
    worker._run_command = mock.Mock(
        side_effect=lambda args, **_kw: subprocess.CompletedProcess(args, 0, output))
    worker._gpu_monitor = mock.Mock()
    worker._gpu_monitor.available.return_value = gpu is not None
    worker._gpu_monitor.poll.return_value = gpu or {}
    return worker


class TestGuestList(unittest.TestCase):
    def collect(self, worker, **patches):
        with mock.patch.object(vm_info, "_cgroup_cpu_usec", return_value=None), \
                mock.patch.object(VmWorker, "_guest_gpus", return_value=("", False)):
            return worker._collect_rows()

    def test_guests_of_this_node_without_templates(self):
        rows, error = self.collect(make_worker())
        self.assertEqual(error, "")
        self.assertEqual([row.vmid for row in rows], [100, 101, 102])
        lxc, vm, stopped = rows
        self.assertEqual((lxc.kind, lxc.name, lxc.cores), ("lxc", "satis-server", 16))
        self.assertAlmostEqual(lxc.memory_mb, 6 * 1024)
        self.assertAlmostEqual(lxc.memory_percent, 25.0)
        self.assertEqual(lxc.uptime_seconds, 90061)
        # Before a second cgroup sample the value Proxmox measured is shown.
        self.assertAlmostEqual(vm.cpu_percent, 50.0)
        self.assertFalse(stopped.running)
        self.assertEqual((stopped.memory_mb, stopped.cpu_percent, stopped.uptime_seconds), (0, 0, 0))
        self.assertIsNone(stopped.gpu_percent)

    def test_renamed_host_still_lists_every_guest(self):
        worker = make_worker()
        worker._node = "renamed"
        rows, _error = self.collect(worker)
        self.assertEqual([row.vmid for row in rows], [100, 101, 102, 200])

    def test_unreadable_output_is_reported(self):
        for output in ("not json", json.dumps({"data": []})):
            with self.subTest(output=output):
                rows, error = self.collect(make_worker(output))
                self.assertEqual(rows, [])
                self.assertTrue(error)

    def test_failing_pvesh_is_reported(self):
        worker = make_worker()
        worker._run_command.side_effect = subprocess.CalledProcessError(
            255, ["pvesh"], "only root can use this command")
        rows, error = self.collect(worker)
        self.assertEqual(rows, [])
        self.assertIn("root", error)

    def test_guest_list_is_cached_between_quick_polls(self):
        worker = make_worker()
        self.collect(worker)
        self.collect(worker)
        self.assertEqual(worker._run_command.call_count, 1)

    def test_cpu_comes_from_the_cgroup_once_there_are_two_samples(self):
        worker = make_worker()
        # 8 cores, 4 s of CPU time in 1 s: half of the VM's cores.
        samples = iter([(0.0, 1_000_000), (1.0, 5_000_000)])
        with mock.patch.object(VmWorker, "_guest_gpus", return_value=("", False)):
            for _ in range(2):
                now, usage = next(samples)
                with mock.patch.object(vm_info.time, "monotonic", return_value=now), \
                        mock.patch.object(vm_info, "_cgroup_cpu_usec", return_value=usage):
                    worker._resources_time = 0.0
                    rows, _error = worker._collect_rows()
        vm = next(row for row in rows if row.vmid == 101)
        self.assertAlmostEqual(vm.cpu_percent, 50.0)

    def test_gpu_use_is_added_up_per_guest(self):
        gpu = {11: {"gpu_percent": 30.0, "vram_mb": 9000.0},
               12: {"gpu_percent": 5.0, "vram_mb": 300.0},
               13: {"gpu_percent": 50.0, "vram_mb": 100.0}}  # a host process
        worker = make_worker(gpu=gpu)
        with mock.patch.object(vm_info, "guest_of_pid", side_effect={11: 100, 12: 100, 13: None}.get), \
                mock.patch.object(VmWorker, "_host_gpu_name", return_value="NVIDIA GeForce RTX 3060"):
            rows, _error = self.collect(worker)
        lxc, vm, stopped = rows
        self.assertEqual((lxc.gpu_percent, lxc.gpu_vram_mb), (35.0, 9300.0))
        # No card in its configuration (a privileged container), but the host has only one.
        self.assertEqual(lxc.gpu, "NVIDIA GeForce RTX 3060")
        self.assertEqual((vm.gpu_percent, vm.gpu_vram_mb, vm.gpu), (0.0, 0.0, ""))
        self.assertIsNone(stopped.gpu_vram_mb)

    def test_passed_through_card_has_a_name_but_no_load(self):
        worker = make_worker(gpu={})
        with mock.patch.object(vm_info, "_cgroup_cpu_usec", return_value=None), \
                mock.patch.object(VmWorker, "_guest_gpus", side_effect=lambda vmid, _kind:
                                  ("NVIDIA GeForce RTX 3060", True) if vmid == 101 else ("", False)):
            rows, _error = worker._collect_rows()
        vm = next(row for row in rows if row.vmid == 101)
        self.assertEqual((vm.gpu, vm.passthrough_gpu), ("NVIDIA GeForce RTX 3060",) * 2)
        self.assertIsNone(vm.gpu_percent)

    def test_missing_proxmox_is_final(self):
        worker = VmWorker()
        worker._pvesh = None
        errors = []
        worker.unavailable.connect(errors.append, Qt.DirectConnection)
        worker.run()
        self.assertEqual(len(errors), 1)
        self.assertFalse(worker.available())


class TestParsing(unittest.TestCase):
    def test_guest_of_a_process_from_its_cgroup(self):
        cases = {
            "0::/lxc/100/ns/system.slice/ollama.service\n": 100,
            "0::/qemu.slice/101.scope\n": 101,
            "0::/system.slice/pvestatd.service\n": None,
            "0::/lxc.monitor/100\n": None,
        }
        for text, expected in cases.items():
            with self.subTest(text=text), \
                    mock.patch("builtins.open", mock.mock_open(read_data=text)):
                self.assertEqual(guest_of_pid(1), expected)

    def test_hostpci_ignores_snapshots(self):
        config = ("name: gaming\nhostpci0: 0000:01:00,pcie=1,x-vga=1\nhostpci1: mapping=gpu2\n"
                  "net0: virtio=AA\n\n[before-update]\nhostpci0: 0000:05:00\n")
        self.assertEqual(parse_hostpci(config), ["0000:01:00,pcie=1,x-vga=1", "mapping=gpu2"])

    def test_pci_mappings_of_this_node(self):
        text = ("pci: gpu2\n\tmap id=10de:2504,node=pve,path=0000:01:00\n"
                "\tmap id=10de:2504,node=other,path=0000:02:00\npci: nic\n\tmap node=pve,path=0000:03:00.0\n")
        self.assertEqual(parse_pci_mappings(text, "pve"),
                         {"gpu2": ["0000:01:00"], "nic": ["0000:03:00.0"]})

    def test_passthrough_lists_only_graphics_cards(self):
        with tempfile.TemporaryDirectory() as root:
            configs = os.path.join(root, "qemu-server")
            devices = os.path.join(root, "devices")
            os.makedirs(configs)
            for address, device_class in (("0000:01:00.0", "0x030000"), ("0000:01:00.1", "0x040300"),
                                          ("0000:03:00.0", "0x020000")):
                os.makedirs(os.path.join(devices, address))
                with open(os.path.join(devices, address, "class"), "w") as f:
                    f.write(device_class + "\n")
            with open(os.path.join(configs, "101.conf"), "w") as f:
                f.write("hostpci0: 01:00,pcie=1\nhostpci1: 0000:03:00.0\n")
            worker = VmWorker()
            with mock.patch.object(vm_info, "_QEMU_CONFIG_DIR", configs), \
                    mock.patch.object(vm_info, "_PCI_DEVICES", devices), \
                    mock.patch.object(vm_info, "_lspci_gpu_name", return_value="NVIDIA GeForce RTX 3060"):
                self.assertEqual(worker._guest_gpus(101, "qemu"), ("NVIDIA GeForce RTX 3060", True))
                self.assertEqual(worker._guest_gpus(102, "qemu"), ("", False))

    def test_devices_handed_into_a_container(self):
        config = ("hostname: satis-server\ndev0: /dev/nvidia0,mode=0666\ndev1: /dev/nvidiactl,mode=0666\n"
                  "dev2: path=/dev/dri/renderD128,gid=104\ndev5: /dev/net/tun,mode=0666\n"
                  "lxc.mount.entry: /dev/dri dev/dri none bind,optional,create=dir\n"
                  "lxc.cgroup2.devices.allow: c 195:* rwm\n[snapshot]\ndev0: /dev/nvidia1\n")
        self.assertEqual(parse_lxc_gpu_devices(config),
                         ["/dev/nvidia0", "/dev/dri/renderD128", "/dev/dri"])

    def test_container_shows_the_card_it_shares(self):
        with tempfile.TemporaryDirectory() as root:
            configs = os.path.join(root, "lxc")
            nvidia = os.path.join(root, "nvidia")
            drm = os.path.join(root, "drm")
            pci = os.path.join(root, "pci")
            for path in (configs, os.path.join(nvidia, "0000:01:00.0"), drm,
                         os.path.join(pci, "0000:0a:00.0")):
                os.makedirs(path)
            with open(os.path.join(nvidia, "0000:01:00.0", "information"), "w") as f:
                f.write("Model: \t\t NVIDIA GeForce RTX 3060\nDevice Minor: \t 0\n")
            for node in ("card1", "renderD129"):
                os.makedirs(os.path.join(drm, node))
                os.symlink(os.path.join(pci, "0000:0a:00.0"), os.path.join(drm, node, "device"))
            with open(os.path.join(configs, "100.conf"), "w") as f:
                f.write("dev0: /dev/nvidia0,mode=0666\ndev1: /dev/nvidiactl\n")
            with open(os.path.join(configs, "104.conf"), "w") as f:
                f.write("dev0: /dev/dri/renderD129,gid=104\n")
            with open(os.path.join(configs, "105.conf"), "w") as f:
                f.write("lxc.mount.entry: /dev/dri dev/dri none bind,optional,create=dir\n")
            names = {"0000:01:00.0": "NVIDIA GeForce RTX 3060", "0000:0a:00.0": "Intel Arc A380"}
            worker = VmWorker()
            with mock.patch.object(vm_info, "_LXC_CONFIG_DIR", configs), \
                    mock.patch.object(vm_info, "_NVIDIA_PROC_GPUS", nvidia), \
                    mock.patch.object(vm_info, "_DRM_CLASS", drm), \
                    mock.patch.object(vm_info, "_lspci_gpu_name", side_effect=names.get):
                self.assertEqual(worker._guest_gpus(100, "lxc"), ("NVIDIA GeForce RTX 3060", False))
                self.assertEqual(worker._guest_gpus(104, "lxc"), ("Intel Arc A380", False))
                self.assertEqual(worker._guest_gpus(105, "lxc"), ("Intel Arc A380", False))
                self.assertEqual(worker._guest_gpus(106, "lxc"), ("", False))

    def test_row_from_a_newer_server(self):
        row = vm_row_from_dict({"vmid": 1, "name": "a", "kind": "qemu", "status": "running",
                                "running": True, "cpu_percent": 1.0, "cores": 1, "memory_mb": 1.0,
                                "memory_max_mb": 2.0, "memory_percent": 50.0, "uptime_seconds": 5,
                                "field_from_the_future": 1})
        self.assertEqual(row.name, "a")


class TestVmsTab(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_page(self):
        from pages.vms_page import VmsPage
        with mock.patch("pages.vms_page.proxmox_available", return_value=False):
            page = VmsPage(Settings())
        self.addCleanup(page.shutdown)
        return page

    def test_tab_follows_the_server(self):
        page = self.make_page()
        changes = []
        page.availabilityChanged.connect(changes.append)
        self.assertFalse(page.available)
        row = {"vmid": 101, "name": "minecraft", "kind": "qemu", "status": "running", "running": True,
               "cpu_percent": 12.0, "cores": 8, "memory_mb": 800.0, "memory_max_mb": 16000.0,
               "memory_percent": 5.0, "uptime_seconds": 90061, "passthrough_gpu": "",
               "gpu_percent": 0.0, "gpu_vram_mb": 0.0}
        page.set_remote_vms([row])
        self.assertTrue(page.available)
        self.assertEqual(page.model.rowCount(), 1)
        self.assertRegex(page.model.index(0, 13).data(), r"^1 \w 01:01$")
        page.set_remote_vms([dict(row, gpu="RTX 3060", passthrough_gpu="RTX 3060")])
        self.assertRegex(page.model.index(0, 10).data(), r"^RTX 3060 \([^()]+\)$")
        page.set_remote_vms(None)  # a server without Proxmox
        self.assertFalse(page.available)
        page.set_remote_vms([row])
        page.set_remote_vms(None, remote=False)  # back to this computer
        self.assertEqual(changes, [True, False, True, False])
        self.assertEqual(page.model.rowCount(), 0)

    def test_main_window_hides_the_tab_without_proxmox(self):
        from app.main_window import MainWindow
        with mock.patch("pages.vms_page.proxmox_available", return_value=False):
            window = MainWindow()
        self.addCleanup(window.close)
        index = window.tabs.indexOf(window._frame_for("vms"))
        self.assertFalse(window.tabs.isTabVisible(index))
        window.vms_page._set_available(True)
        self.assertTrue(window.tabs.isTabVisible(index))
        window.tabs.setCurrentIndex(index)
        window.vms_page._set_available(False)
        self.assertFalse(window.tabs.isTabVisible(index))
        self.assertEqual(window.tabs.currentIndex(), 0)


if __name__ == "__main__":
    unittest.main()

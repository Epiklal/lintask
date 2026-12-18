"""NVIDIA readings through NVML: the same values as from nvidia-smi, without starting it.
The library is a stand-in that answers like libnvidia-ml.so.1 of an RTX 3060."""
import ctypes
import unittest
from unittest import mock

from app import nvml, system_info
from app.nvml import Nvml

SUCCESS, NOT_SUPPORTED, NOT_FOUND, INSUFFICIENT_SIZE = 0, 3, 6, 7
MIB = 1024 * 1024


def _set(ref, **values):
    for name, value in values.items():
        setattr(ref._obj, name, value)


class FakeLibrary:
    """Answers the NVML calls the way the driver does; `samples` and `apps` are the
    per-process numbers of GPU 0."""

    def __init__(self, gpus=1, samples=(), apps=(), with_jpeg=True):
        self.gpus = gpus
        self.samples = list(samples)  # (pid, sm %)
        self.apps = list(apps)  # (pid, bytes)
        self.utilization_calls = 0
        if not with_jpeg:
            self.nvmlDeviceGetJpgUtilization = None

    def __getattr__(self, name):
        raise AttributeError(name)  # a function this driver's library lacks

    def nvmlDeviceGetCount_v2(self, count):
        _set(count, value=self.gpus)
        return SUCCESS

    def nvmlDeviceGetHandleByIndex_v2(self, index, handle):
        if index.value >= self.gpus:
            return 2  # NVML_ERROR_INVALID_ARGUMENT
        _set(handle, value=100 + index.value)
        return SUCCESS

    def nvmlDeviceGetName(self, _handle, buffer, _length):
        buffer.value = b"NVIDIA GeForce RTX 3060"
        return SUCCESS

    def nvmlDeviceGetUtilizationRates(self, _handle, ref):
        self.utilization_calls += 1
        _set(ref, gpu=12, memory=5)
        return SUCCESS

    def nvmlDeviceGetMemoryInfo_v2(self, _handle, ref):
        _set(ref, total=12288 * MIB, reserved=357 * MIB, used=9349 * MIB,
             free=(12288 - 9349 - 357) * MIB)
        return SUCCESS

    def nvmlDeviceGetTemperature(self, _handle, _sensor, ref):
        _set(ref, value=35)
        return SUCCESS

    def nvmlDeviceGetPowerUsage(self, _handle, ref):
        _set(ref, value=15_670)
        return SUCCESS

    def nvmlDeviceGetCurrPcieLinkGeneration(self, _handle, ref):
        _set(ref, value=1)
        return SUCCESS

    def nvmlDeviceGetCurrPcieLinkWidth(self, _handle, ref):
        _set(ref, value=16)
        return SUCCESS

    def nvmlDeviceGetMaxPcieLinkGeneration(self, _handle, ref):
        _set(ref, value=4)
        return SUCCESS

    def nvmlDeviceGetMaxPcieLinkWidth(self, _handle, ref):
        _set(ref, value=16)
        return SUCCESS

    def nvmlDeviceGetEncoderUtilization(self, _handle, ref, _period):
        _set(ref, value=0)
        return SUCCESS

    def nvmlDeviceGetDecoderUtilization(self, _handle, ref, _period):
        _set(ref, value=3)
        return SUCCESS

    def nvmlDeviceGetJpgUtilization(self, _handle, ref, _period):
        _set(ref, value=7)
        return SUCCESS

    def nvmlDeviceGetPcieThroughput(self, _handle, counter, ref):
        _set(ref, value=40 * 1024 if counter.value == 0 else 250 * 1024)  # 0 = TX
        return SUCCESS

    def nvmlDeviceGetProcessUtilization(self, _handle, samples, count, _since):
        if not self.samples:
            return NOT_FOUND
        if samples is None or count._obj.value < len(self.samples):
            _set(count, value=len(self.samples))
            return INSUFFICIENT_SIZE
        for slot, (pid, sm) in zip(samples, self.samples):
            slot.pid, slot.smUtil = pid, sm
        _set(count, value=len(self.samples))
        self.samples = []  # NVML hands every sample out once
        return SUCCESS

    def nvmlDeviceGetComputeRunningProcesses_v3(self, _handle, count, infos):
        if infos is None or count._obj.value < len(self.apps):
            _set(count, value=len(self.apps))
            return INSUFFICIENT_SIZE if self.apps else SUCCESS
        for slot, (pid, used) in zip(infos, self.apps):
            slot.pid, slot.usedGpuMemory = pid, used
        _set(count, value=len(self.apps))
        return SUCCESS


class TestReadings(unittest.TestCase):
    def test_card_values_match_the_nvidia_smi_row(self):
        library = Nvml(FakeLibrary())
        row = system_info._nvml_row(library, 0)
        from_smi = system_info._parse_nvidia_row(
            "NVIDIA GeForce RTX 3060, 12, 9349, 12288, 35, 15.67, 1, 16, 4, 16".split(", "))
        self.assertEqual(row, from_smi)

    def test_engines_and_pcie_traffic_match_dmon(self):
        sample = Nvml(FakeLibrary()).engines(0)
        self.assertEqual(sample, {
            "engines": {"3D": 12.0, "Memory Controller": 5.0, "Video Encode": 0.0,
                        "Video Decode": 3.0, "JPEG": 7.0},
            "pcie": {"rx_mb_s": 250.0, "tx_mb_s": 40.0},
        })

    def test_a_driver_without_the_jpeg_call_leaves_jpeg_out(self):
        sample = Nvml(FakeLibrary(with_jpeg=False)).engines(0)
        self.assertNotIn("JPEG", sample["engines"])

    def test_unknown_gpu_gives_nothing(self):
        library = Nvml(FakeLibrary())
        self.assertIsNone(library.stats(3))
        self.assertIsNone(library.engines(3))
        self.assertEqual(library.processes([3]), {})

    def test_processes_mean_load_and_memory(self):
        library = Nvml(FakeLibrary(samples=[(4242, 30), (4242, 50), (77, 4)],
                                   apps=[(4242, 512 * MIB), (99, 2**64 - 1)]))
        self.assertEqual(library.processes([0]), {
            4242: {"gpu_percent": 40.0, "vram_mb": 512.0},
            77: {"gpu_percent": 4.0},
            99: {"vram_mb": 0.0},  # the driver can't tell this one's memory
        })

    def test_no_processes(self):
        self.assertEqual(Nvml(FakeLibrary()).processes([0]), {})


class TestLoading(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.multiple(nvml, _loaded=None, _load_tried=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_driver_library_means_none(self):
        with mock.patch.object(nvml.ctypes, "CDLL", side_effect=OSError("not found")):
            self.assertIsNone(nvml.load())

    def test_failed_init_means_none(self):
        library = mock.Mock()
        library.nvmlInit_v2.return_value = 9  # NVML_ERROR_DRIVER_NOT_LOADED
        with mock.patch.object(nvml.ctypes, "CDLL", return_value=library):
            self.assertIsNone(nvml.load())

    def test_loaded_once(self):
        library = mock.Mock()
        library.nvmlInit_v2.return_value = SUCCESS
        with mock.patch.object(nvml.ctypes, "CDLL", return_value=library) as cdll:
            self.assertIs(nvml.load(), nvml.load())
        cdll.assert_called_once_with("libnvidia-ml.so.1")


class TestMonitorsUseNvml(unittest.TestCase):
    """With NVML the monitors start no nvidia-smi at all."""

    def setUp(self):
        system_info.clear_nvidia_cache()
        self.addCleanup(system_info.clear_nvidia_cache)
        no_programs = mock.patch.object(
            system_info.subprocess, "check_output",
            side_effect=AssertionError("nvidia-smi started although NVML answers"))
        no_programs.start()
        self.addCleanup(no_programs.stop)

    def _with_library(self, library):
        patcher = mock.patch.object(system_info, "_nvml", return_value=Nvml(library))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_card_monitor(self):
        self._with_library(FakeLibrary())
        with mock.patch.object(system_info, "_NVIDIA_SMI", "/usr/bin/nvidia-smi"):
            monitor = system_info.GpuSystemMonitor(
                {"backend": "nvidia", "index": 0, "pci_slot": "0000:01:00.0",
                 "driver_version": "620.70.10"})
            snapshot = monitor.poll()
        self.assertEqual(snapshot["percent"], 12.0)
        self.assertEqual(snapshot["engines"]["JPEG"], 7.0)
        self.assertEqual(snapshot["pcie"]["rx_mb_s"], 250.0)
        self.assertEqual(snapshot["pcie"]["max_generation"], "Gen 4")
        self.assertEqual(snapshot["driver_version"], "620.70.10")

    def test_several_cards_in_one_round(self):
        self._with_library(FakeLibrary(gpus=2))
        with mock.patch.object(system_info, "_NVIDIA_SMI", "/usr/bin/nvidia-smi"):
            monitors = [system_info.GpuSystemMonitor(
                {"backend": "nvidia", "index": index, "pci_slot": f"0000:0{index + 1}:00.0",
                 "driver_version": "620.70.10"}) for index in range(2)]
            snapshots = system_info.poll_gpus(monitors)
        self.assertEqual([snapshot["vram_total_mb"] for snapshot in snapshots], [12288.0] * 2)
        self.assertEqual([snapshot["engines"]["3D"] for snapshot in snapshots], [12.0] * 2)

    def test_process_list_and_vms_tab_share_the_samples(self):
        # NVML hands each sample out once: the second monitor must see the same load.
        self._with_library(FakeLibrary(samples=[(4242, 30)], apps=[(4242, 512 * MIB)]))
        first = system_info.GpuMonitor.__new__(system_info.GpuMonitor)
        second = system_info.GpuMonitor.__new__(system_info.GpuMonitor)
        for monitor in (first, second):
            monitor._nvidia = "/usr/bin/nvidia-smi"
        expected = {4242: {"gpu_percent": 30.0, "vram_mb": 512.0}}
        self.assertEqual(first._poll_nvidia(), expected)
        self.assertEqual(second._poll_nvidia(), expected)


class TestStructures(unittest.TestCase):
    def test_layouts_of_the_nvml_headers(self):
        # nvml.h: nvmlProcessInfo_t (v2/v3 calls) is pid, used memory, two instance ids.
        self.assertEqual(ctypes.sizeof(nvml._ProcessInfo), 24)
        self.assertEqual(ctypes.sizeof(nvml._ProcessSample), 32)
        self.assertEqual(nvml._MEMORY_V2_VERSION, 40 | (2 << 24))


if __name__ == "__main__":
    unittest.main()

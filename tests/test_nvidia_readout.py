"""NVIDIA readout: PCIe link, PCIe throughput and the JPEG engine, from real nvidia-smi output."""
import unittest
from unittest import mock

from app import system_info
from app.system_info import (
    GpuSystemMonitor,
    _parse_nvidia_dmon,
    _parse_nvidia_row,
    _pcie_link_info,
)

# nvidia-smi 550 on a GeForce RTX 3060 (driver 620 prints the same columns).
DMON_UT = """\
# gpu     sm    mem    enc    dec    jpg    ofa  rxpci  txpci
# Idx      %      %      %      %      %      %   MB/s   MB/s
    0     12      5      0      3      7      0    250     40
"""
# Older drivers: no jpg/ofa, a "-" where the card cannot report.
DMON_OLD = """\
# gpu     sm    mem    enc    dec  rxpci  txpci
# Idx      %      %      %      %   MB/s   MB/s
    0      4      -      0      0     10      2
"""
QUERY_ROW = "0, NVIDIA GeForce RTX 3060, 0, 9355, 12288, 35, 13.40, 1, 16, 4, 16"


class TestPcieLink(unittest.TestCase):
    def test_generation_numbers_from_nvidia_smi(self):
        link = _pcie_link_info("1", "16", "4", "16")
        self.assertEqual(link["generation"], "Gen 1")
        self.assertEqual(link["max_generation"], "Gen 4")
        self.assertEqual(link["current_speed_gt_s"], 2.5)
        self.assertEqual(link["max_speed_gt_s"], 16.0)
        self.assertEqual(link["current_width"], 16)
        self.assertAlmostEqual(link["bandwidth_gb_s"], 2.5 * 0.8 * 16 / 8)

    def test_sysfs_speeds_still_work(self):
        link = _pcie_link_info("16.0 GT/s PCIe", "8", "16.0 GT/s PCIe", "16")
        self.assertEqual(link["generation"], "Gen 4")
        self.assertEqual(link["current_width"], 8)

    def test_unknown_values_stay_empty(self):
        link = _pcie_link_info("[N/A]", "[N/A]", "", "")
        self.assertIsNone(link["generation"])
        self.assertIsNone(link["bandwidth_gb_s"])

    def test_query_row_carries_the_link(self):
        row = _parse_nvidia_row([part.strip() for part in QUERY_ROW.split(",")][1:])
        self.assertEqual(row["pcie"]["generation"], "Gen 1")
        self.assertEqual(row["pcie"]["max_generation"], "Gen 4")
        self.assertEqual(row["vram_total_mb"], 12288)

    def test_query_has_no_field_nvidia_smi_rejects(self):
        self.assertNotIn("tx_util", system_info._NVIDIA_FIELDS)
        self.assertNotIn("rx_util", system_info._NVIDIA_FIELDS)


class TestDmon(unittest.TestCase):
    def test_engines_jpeg_and_pcie_throughput(self):
        sample = _parse_nvidia_dmon(DMON_UT)[0]
        self.assertEqual(sample["engines"], {"3D": 12.0, "Memory Controller": 5.0,
                                             "Video Encode": 0.0, "Video Decode": 3.0,
                                             "JPEG": 7.0})
        self.assertEqual(sample["pcie"], {"rx_mb_s": 250.0, "tx_mb_s": 40.0})

    def test_columns_are_found_by_header(self):
        sample = _parse_nvidia_dmon(DMON_OLD)[0]
        self.assertEqual(sample["engines"], {"3D": 4.0, "Video Encode": 0.0,
                                             "Video Decode": 0.0})
        self.assertEqual(sample["pcie"], {"rx_mb_s": 10.0, "tx_mb_s": 2.0})

    def test_monitor_combines_query_and_dmon(self):
        def check_output(command, **_kwargs):
            return DMON_UT if "dmon" in command else QUERY_ROW.split(", ", 1)[1] + "\n"

        with mock.patch.object(system_info, "_NVIDIA_SMI", "/usr/bin/nvidia-smi"):
            monitor = GpuSystemMonitor({"backend": "nvidia", "index": 0,
                                        "pci_slot": "0000:01:00.0", "driver_version": "620.70.10"})
            with mock.patch.object(system_info.subprocess, "check_output",
                                   side_effect=check_output) as called:
                snapshot = monitor.poll()
        dmon_call = next(call.args[0] for call in called.call_args_list if "dmon" in call.args[0])
        self.assertIn("ut", dmon_call)
        self.assertEqual(snapshot["engines"]["JPEG"], 7.0)
        self.assertEqual(snapshot["pcie"]["rx_mb_s"], 250.0)
        self.assertEqual(snapshot["pcie"]["tx_mb_s"], 40.0)
        self.assertEqual(snapshot["pcie"]["max_generation"], "Gen 4")


if __name__ == "__main__":
    unittest.main()

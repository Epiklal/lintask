"""The SMART details of a disk: what is read out of smartctl's answer, the history each
disk gets in the SQLite file, the server's API for it, and the fold on the performance
page that shows all of it."""
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from app import smart_info, system_info  # noqa: E402
from app.history import (  # noqa: E402
    MAX_POINTS,
    SMART_BUCKET,
    SMART_COLUMNS,
    SMART_HOURLY_KEEP,
    SMART_KEEP,
    HistoryStore,
    parse_smart_query,
    validate_payload,
)
from app.i18n import language_override  # noqa: E402
from app.remote_client import fetch_smart_history  # noqa: E402
from app.remote_server import HardwareCache, MonitoringHandler  # noqa: E402
from app.smart_info import (  # noqa: E402
    clean,
    defective_sectors,
    headline,
    health_level,
    healthy_sectors,
    history_key,
    parse_smartctl,
    summary_rows,
)
from tests.test_gpu_multi import FakeMonitor  # noqa: E402
from widgets.history_chart import zoomed_axis  # noqa: E402

TOKEN = "correct-token"
START = 1_700_000_000 // 86400 * 86400
HOUR, DAY = 3600, 86400


def attribute(number, name, value, worst, thresh, raw, string=None, failed=""):
    return {"id": number, "name": name, "value": value, "worst": worst, "thresh": thresh,
            "when_failed": failed, "raw": {"value": raw, "string": string or str(raw)}}


# Shaped like the answers of `smartctl --all --json=o`.
HDD = {
    "model_name": "Test HDD", "serial_number": "WD-TEST123",
    "user_capacity": {"blocks": 3907029168, "bytes": 2000398934016},
    "rotation_rate": 5400,
    "smart_status": {"passed": True},
    "ata_smart_attributes": {"table": [
        attribute(5, "Reallocated_Sector_Ct", 199, 199, 140, 8),
        attribute(9, "Power_On_Hours", 71, 71, 0, 21534),
        attribute(12, "Power_Cycle_Count", 99, 99, 0, 1841),
        attribute(194, "Temperature_Celsius", 113, 98, 0, 34, "34 (Min/Max 17/49)"),
        attribute(196, "Reallocated_Event_Count", 198, 198, 0, 2),
        attribute(197, "Current_Pending_Sector", 200, 200, 0, 3),
        attribute(198, "Offline_Uncorrectable", 200, 200, 0, 2),
        attribute(199, "UDMA_CRC_Error_Count", 200, 200, 0, 0),
    ]},
    "power_on_time": {"hours": 21534}, "power_cycle_count": 1841,
    "temperature": {"current": 34},
    "ata_smart_error_log": {"summary": {"revision": 1, "count": 0}},
    "ata_smart_self_test_log": {"standard": {"table": [
        {"type": {"string": "Short offline"},
         "status": {"string": "Completed without error", "passed": True},
         "lifetime_hours": 21500},
        {"type": {"string": "Short offline"},
         "status": {"string": "Completed: read failure", "passed": False},
         "lifetime_hours": 20000},
    ]}},
}
SATA_SSD = {
    "serial_number": "SSD-TEST", "rotation_rate": 0,
    "user_capacity": {"blocks": 1000215216},
    "smart_status": {"passed": True},
    "ata_smart_attributes": {"table": [
        attribute(5, "Reallocated_Sector_Ct", 100, 100, 10, 0),
        attribute(177, "Wear_Leveling_Count", 93, 93, 0, 121),
        attribute(241, "Total_LBAs_Written", 99, 99, 0, 2 * 1024 ** 3),
    ]},
}
NVME = {
    "model_name": "Test NVMe", "serial_number": "NVME-TEST",
    "user_capacity": {"blocks": 1953525168},
    "smart_status": {"passed": True, "nvme": {"value": 0}},
    "nvme_smart_health_information_log": {
        "critical_warning": 0, "temperature": 41, "available_spare": 100,
        "available_spare_threshold": 10, "percentage_used": 7,
        "data_units_read": 1000, "data_units_written": 2000,
        "power_cycles": 1422, "power_on_hours": 9120, "unsafe_shutdowns": 61,
        "media_errors": 0, "num_err_log_entries": 4},
}


class EnglishTestCase(unittest.TestCase):
    def setUp(self):
        override = language_override("en")
        override.__enter__()
        self.addCleanup(override.__exit__, None, None, None)


class TestReading(unittest.TestCase):
    def test_a_hard_disk_tells_its_sectors(self):
        reading = parse_smartctl(HDD)
        self.assertEqual(reading["total_sectors"], 3907029168)
        self.assertEqual(reading["reallocated_sectors"], 8)
        self.assertEqual(reading["pending_sectors"], 3)
        self.assertEqual(reading["uncorrectable_sectors"], 2)
        self.assertEqual(reading["reallocated_events"], 2)
        self.assertEqual(reading["crc_errors"], 0)
        self.assertEqual(reading["error_log_entries"], 0)
        self.assertIs(reading["health_passed"], True)
        self.assertEqual(reading["serial"], "WD-TEST123")

    def test_the_values_shown_before_are_still_there(self):
        reading = parse_smartctl(HDD)
        self.assertEqual((reading["temp_c"], reading["power_cycles"], reading["power_on_hours"]),
                         (34, 1841, 21534))
        self.assertIsNone(reading["read_bytes_total"])
        nvme = parse_smartctl(NVME)
        self.assertEqual(nvme["read_bytes_total"], 1000 * 512_000)
        self.assertEqual(nvme["write_bytes_total"], 2000 * 512_000)
        self.assertEqual((nvme["temp_c"], nvme["power_cycles"], nvme["power_on_hours"]),
                         (41, 1422, 9120))

    def test_the_newest_self_test_counts(self):
        reading = parse_smartctl(HDD)
        self.assertIs(reading["self_test_passed"], True)
        self.assertEqual(reading["self_test_hours"], 21500)

    def test_every_attribute_is_listed(self):
        rows = parse_smartctl(HDD)["attributes"]
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[0], {"id": 5, "name": "Reallocated_Sector_Ct", "value": 199,
                                   "worst": 199, "thresh": 140, "raw": "8", "failed": ""})
        self.assertEqual(rows[3]["raw"], "34 (Min/Max 17/49)")

    def test_an_nvme_disk_has_spare_and_wear_instead_of_sectors(self):
        reading = parse_smartctl(NVME)
        self.assertEqual(reading["life_used_percent"], 7)
        self.assertEqual(reading["available_spare_percent"], 100)
        self.assertEqual(reading["available_spare_threshold"], 10)
        self.assertEqual(reading["media_errors"], 0)
        self.assertEqual(reading["error_log_entries"], 4)
        self.assertEqual(reading["unsafe_shutdowns"], 61)
        self.assertIsNone(reading["reallocated_sectors"])
        names = {row["name"]: row["raw"] for row in reading["attributes"]}
        self.assertEqual(names["Available spare"], "100 %")
        self.assertTrue(all(row["id"] is None for row in reading["attributes"]))

    def test_a_sata_ssd_tells_its_wear_and_what_was_written(self):
        reading = parse_smartctl(SATA_SSD)
        self.assertEqual(reading["life_used_percent"], 7)
        self.assertEqual(reading["write_bytes_total"], 2 * 1024 ** 3 * 512)

    def test_an_answer_without_data_gives_an_empty_reading(self):
        for answer in ({}, {"smartctl": {"exit_status": 2}}, {"ata_smart_attributes": "x",
                                                              "temperature": 5,
                                                              "user_capacity": []}):
            with self.subTest(answer=answer):
                reading = parse_smartctl(answer)
                self.assertFalse(smart_info.has_data(reading))
                self.assertIsNone(health_level(reading))

    def test_broken_rows_are_skipped(self):
        reading = parse_smartctl({"ata_smart_attributes": {"table": [
            None, "x", {"id": "5", "name": 7, "raw": {"value": "many"}},
            attribute(5, "Reallocated_Sector_Ct", 100, 100, 10, 1)]}})
        self.assertEqual(reading["reallocated_sectors"], 1)

    def test_the_helper_and_smartctl_answers_go_through_the_same_reading(self):
        def run(command, timeout):
            return SimpleNamespace(stdout=json.dumps(HDD))

        with mock.patch.object(system_info, "smart_helper", return_value="/helper"), \
                mock.patch.object(system_info.shutil, "which", return_value=None):
            reading = system_info._smartctl_disk_stats("sda", run=run)
        self.assertEqual(reading["reallocated_sectors"], 8)
        with mock.patch.object(system_info, "smart_helper", return_value="/helper"), \
                mock.patch.object(system_info.shutil, "which", return_value=None):
            self.assertEqual(system_info._smartctl_disk_stats(
                "sda", run=lambda command, timeout: SimpleNamespace(stdout="[1]")), {})


class TestVerdict(EnglishTestCase):
    def test_defective_and_healthy_sectors(self):
        reading = parse_smartctl(HDD)
        # 8 replaced, and 3 unreadable ones of which 2 were found by the offline scan.
        self.assertEqual(defective_sectors(reading), 11)
        self.assertEqual(healthy_sectors(reading), 3907029168 - 11)
        self.assertIsNone(defective_sectors(parse_smartctl(NVME)))
        self.assertIsNone(healthy_sectors(parse_smartctl(NVME)))

    def test_more_defective_sectors_than_the_disk_has_are_not_believed(self):
        self.assertIsNone(healthy_sectors({"total_sectors": 10, "reallocated_sectors": 11}))

    def test_levels(self):
        self.assertEqual(health_level(parse_smartctl(NVME)), "ok")
        self.assertEqual(health_level(parse_smartctl(HDD)), "warning")
        self.assertEqual(health_level({"health_passed": False}), "bad")
        self.assertEqual(health_level({"health_passed": True, "critical_warning": 4}), "bad")
        self.assertEqual(health_level({"health_passed": True, "life_used_percent": 95}), "warning")
        self.assertEqual(health_level({"health_passed": True, "available_spare_percent": 9,
                                       "available_spare_threshold": 10}), "warning")
        self.assertEqual(health_level({"health_passed": True, "media_errors": 1}), "warning")
        self.assertEqual(health_level({"health_passed": True, "self_test_passed": False}),
                         "warning")
        self.assertEqual(health_level({"attributes": [{"failed": "now"}]}), "bad")
        self.assertEqual(health_level({"attributes": [{"failed": "past"}]}), "warning")
        self.assertIsNone(health_level({}))

    def test_an_older_server_without_health_values_is_not_called_good(self):
        reading = clean({"temp_c": 35.0, "power_cycles": 56.0, "power_on_hours": 1234.0,
                         "read_bytes_total": 1.0, "write_bytes_total": 2.0})
        self.assertIsNone(health_level(reading))
        self.assertEqual(headline(reading), "Not available")
        self.assertEqual(summary_rows(reading), [])

    def test_headline(self):
        self.assertEqual(headline(parse_smartctl(HDD)), "Warning · 11 defective sectors")
        self.assertEqual(headline(parse_smartctl(NVME)), "Good · 0 media errors · 7 % life used")
        self.assertEqual(headline({}), "Not available")

    def test_summary(self):
        rows = dict(summary_rows(parse_smartctl(HDD)))
        self.assertEqual(rows["Health"], "Warning")
        self.assertEqual(rows["SMART status"], "Passed")
        self.assertEqual(rows["Defective sectors"], "11")
        self.assertEqual(rows["Healthy sectors"], "3,907,029,157 (99.9999 %)")
        self.assertEqual(rows["Reallocated sectors"], "8")
        self.assertEqual(rows["Pending sectors"], "3")
        self.assertEqual(rows["Last self-test"], "Passed (at 21,500 power-on hours)")
        nvme = dict(summary_rows(parse_smartctl(NVME)))
        self.assertEqual(nvme["Available spare"], "100 % (critical below 10 %)")
        self.assertEqual(nvme["Life used"], "7 %")
        self.assertNotIn("Defective sectors", nvme)
        self.assertEqual(summary_rows({}), [])

    def test_healthy_sectors_are_never_rounded_up_to_all_of_them(self):
        rows = dict(summary_rows({"total_sectors": 10 ** 10, "reallocated_sectors": 1}))
        self.assertIn("(99.9999 %)", rows["Healthy sectors"])
        rows = dict(summary_rows({"total_sectors": 10 ** 10, "reallocated_sectors": 0}))
        self.assertEqual(rows["Healthy sectors"], "10,000,000,000 (100 %)")

    def test_german_numbers(self):
        with language_override("de"):
            rows = dict(summary_rows(parse_smartctl(HDD)))
            self.assertEqual(rows["Heile Sektoren"], "3.907.029.157 (99,9999 %)")


class TestClean(unittest.TestCase):
    def test_a_real_reading_stays_as_it_is(self):
        reading = parse_smartctl(HDD)
        serial = reading.pop("serial")
        self.assertEqual(clean(reading), reading)
        self.assertEqual(serial, "WD-TEST123")

    def test_what_a_server_sends_may_be_anything(self):
        huge = 10.0 ** 300
        for garbage in (None, [], "smart", 5):
            self.assertEqual(clean(garbage), {})
        reading = clean({
            "temp_c": "hot", "reallocated_sectors": huge, "pending_sectors": float("nan"),
            "power_cycles": True, "health_passed": "yes", "self_test_passed": 1,
            "total_sectors": 100.0, "serial": "SECRET", "unknown": {"x": 1},
            "attributes": [5, {"id": "x", "name": "<b>bold</b>" + "x" * 200,
                               "value": [], "raw": "a\nb\x00c", "failed": {}},
                           *({"id": 1} for _ in range(500))],
        })
        self.assertIsNone(reading["temp_c"])
        self.assertIsNone(reading["reallocated_sectors"])
        self.assertIsNone(reading["pending_sectors"])
        self.assertIsNone(reading["power_cycles"])
        self.assertIsNone(reading["health_passed"])
        self.assertIsNone(reading["self_test_passed"])
        self.assertEqual(reading["total_sectors"], 100.0)
        self.assertNotIn("serial", reading)
        self.assertNotIn("unknown", reading)
        self.assertLessEqual(len(reading["attributes"]), smart_info.MAX_ATTRIBUTES)
        first = reading["attributes"][0]
        self.assertIsNone(first["id"])
        self.assertLessEqual(len(first["name"]), 48)
        self.assertEqual(first["raw"], "a b c")
        self.assertEqual(first["failed"], "")
        # Whatever came through can be shown without raising.
        health_level(reading), headline(reading), summary_rows(reading)

    def test_the_history_is_filed_under_the_serial_number(self):
        self.assertEqual(history_key("sda", parse_smartctl(HDD)), "WD-TEST123")
        self.assertEqual(history_key("sda", {}), "sda")
        self.assertEqual(history_key("sda", {"serial": 5}), "sda")


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.sqlite3"
        self.store = HistoryStore(self.path)
        self.addCleanup(self.store.close)

    def column(self, name: str, disk: str = "disk", seconds: int = 30 * DAY,
               now: float = START) -> list:
        payload = self.store.query_smart(disk, seconds, now=now)
        index = payload["columns"].index(name)
        return [row[index] for row in payload["rows"]]


class TestSmartStore(StoreTestCase):
    def test_a_reading_comes_back(self):
        self.store.record_smart("disk", {"temp_c": 34.0, "reallocated_sectors": 8.0}, now=START)
        payload = self.store.query_smart("disk", 7 * DAY, now=START)
        self.assertEqual(payload["columns"], list(SMART_COLUMNS))
        self.assertEqual(payload["rows"][0][0], START)
        self.assertEqual(self.column("temp_c"), [34.0])
        self.assertEqual(self.column("reallocated_sectors"), [8.0])
        self.assertEqual(self.column("pending_sectors"), [None])
        validate_payload(payload, SMART_KEEP)

    def test_the_last_reading_of_an_hour_stays(self):
        for minute, sectors in ((0, 1.0), (20, 2.0), (59, 3.0)):
            self.store.record_smart("disk", {"reallocated_sectors": sectors},
                                    now=START + minute * 60)
        self.store.record_smart("disk", {"reallocated_sectors": 4.0}, now=START + HOUR)
        self.assertEqual(self.column("reallocated_sectors", now=START + HOUR), [3.0, 4.0])

    def test_each_disk_has_its_own_history(self):
        self.store.record_smart("one", {"temp_c": 30.0}, now=START)
        self.store.record_smart("two", {"temp_c": 40.0}, now=START)
        self.assertEqual(self.column("temp_c", "one"), [30.0])
        self.assertEqual(self.column("temp_c", "two"), [40.0])
        self.assertEqual(self.column("temp_c", "three"), [])

    def test_nothing_without_a_value_or_a_name_is_stored(self):
        self.store.record_smart("disk", {"temp_c": None, "attributes": [1]}, now=START)
        self.store.record_smart("", {"temp_c": 30.0}, now=START)
        self.store.record_smart("x" * 65, {"temp_c": 30.0}, now=START)
        self.store.record_smart("disk", {"temp_c": float("inf")}, now=START)
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM smart").fetchone()[0], 0)

    def test_after_a_month_one_reading_per_day_stays_the_last_one(self):
        for hour in range(48):
            self.store.record_smart("disk", {"power_on_hours": float(hour)},
                                    now=START + hour * HOUR)
            self.store.record_smart("other", {"power_on_hours": 100.0 + hour},
                                    now=START + hour * HOUR)
        later = START + 2 * DAY + SMART_HOURLY_KEEP
        self.store.record_smart("disk", {"power_on_hours": 999.0}, now=later)
        self.assertEqual(self.column("power_on_hours", seconds=60 * DAY, now=later),
                         [23.0, 47.0, 999.0])
        self.assertEqual(self.column("power_on_hours", "other", 60 * DAY, later),
                         [123.0, 147.0])

    def test_readings_are_dropped_after_ten_years(self):
        self.store.record_smart("disk", {"temp_c": 30.0}, now=START)
        self.store.record_smart("disk", {"temp_c": 31.0}, now=START + SMART_KEEP + DAY)
        self.assertEqual(self.column("temp_c", now=START + SMART_KEEP + DAY), [31.0])

    def test_a_clock_that_starts_in_the_past_deletes_nothing(self):
        self.store.record_smart("disk", {"temp_c": 30.0}, now=START)
        self.store.record_smart("disk", {"temp_c": 31.0}, now=START + DAY)
        # An empty mainboard battery: the computer believes it is the year 2000.
        self.store.record_smart("disk", {"temp_c": 20.0}, now=946_684_800)
        self.assertEqual(self.column("temp_c", now=START + DAY), [30.0, 31.0])

    def test_a_long_range_returns_no_more_points_than_a_chart_can_show(self):
        for day in range(0, 4 * 365, 1):
            self.store._db.execute("INSERT INTO smart (disk, bucket, temp_c) VALUES (?, ?, ?)",
                                   ("disk", START + day * DAY, float(day)))
        payload = self.store.query_smart("disk", SMART_KEEP, now=START + 4 * 365 * DAY)
        self.assertLessEqual(len(payload["rows"]), MAX_POINTS + 1)
        validate_payload(payload, SMART_KEEP)
        # The newest reading of each step is the one that is shown.
        self.assertEqual(payload["rows"][-1][payload["columns"].index("temp_c")], 4 * 365 - 1)

    def test_a_range_shows_only_what_is_inside_it(self):
        self.store.record_smart("disk", {"temp_c": 30.0}, now=START)
        self.store.record_smart("disk", {"temp_c": 31.0}, now=START + 20 * DAY)
        self.assertEqual(self.column("temp_c", seconds=7 * DAY, now=START + 20 * DAY), [31.0])
        with self.assertRaises(ValueError):
            self.store.query_smart("disk", SMART_KEEP + 1)

    def test_clear_removes_the_readings_too(self):
        self.store.record_smart("disk", {"temp_c": 30.0}, now=START)
        self.store.clear()
        self.assertEqual(self.column("temp_c"), [])
        self.store.record_smart("disk", {"temp_c": 31.0}, now=START + HOUR)
        self.assertEqual(self.column("temp_c", now=START + HOUR), [31.0])

    def test_a_file_from_before_the_smart_history_gets_the_table(self):
        self.store._db.execute("DROP TABLE smart")
        self.store.close()
        self.store = HistoryStore(self.path)
        self.addCleanup(self.store.close)
        self.store.record({"cpu": 5.0}, now=START)
        self.store.record_smart("disk", {"temp_c": 30.0}, now=START)
        self.assertEqual(self.column("temp_c"), [30.0])

    def test_query(self):
        self.assertEqual(parse_smart_query("device=nvme0n1&seconds=3600"), ("nvme0n1", 3600))
        self.assertEqual(parse_smart_query(f"device=sda&seconds={SMART_KEEP}")[1], SMART_KEEP)
        for query in ("", "device=sda", "seconds=3600", "seconds=3600&device=sda",
                      "device=&seconds=3600", "device=../sda&seconds=3600",
                      "device=sd%61&seconds=3600", "device=sda&seconds=59",
                      f"device=sda&seconds={SMART_KEEP + 1}", "device=sda&seconds=3600&x=1",
                      "device=" + "a" * 65 + "&seconds=3600", "device=sda'--&seconds=3600"):
            with self.subTest(query=query), self.assertRaises(ValueError):
                parse_smart_query(query)

    def test_the_bucket_is_an_hour(self):
        self.assertEqual(SMART_BUCKET, HOUR)


class TestHardwareCache(unittest.TestCase):
    def cache(self, readings, on_reading=None):
        cache = HardwareCache(list(readings), lambda device: readings[device], lambda: None,
                              lambda: True)
        cache.on_reading = on_reading
        cache.refresh()
        return cache

    def test_the_serial_number_stays_on_the_server(self):
        cache = self.cache({"sda": parse_smartctl(HDD)})
        self.assertNotIn("serial", cache.smart("sda"))
        self.assertEqual(cache.smart("sda")["reallocated_sectors"], 8)
        self.assertNotIn("WD-TEST123", json.dumps(cache.smart("sda")))

    def test_the_history_key_is_only_known_for_the_servers_disks(self):
        cache = self.cache({"sda": parse_smartctl(HDD), "sdb": {}})
        self.assertEqual(cache.history_key("sda"), "WD-TEST123")
        self.assertEqual(cache.history_key("sdb"), "sdb")
        self.assertIsNone(cache.history_key("sdc"))

    def test_each_reading_is_handed_on_for_recording(self):
        recorded = []
        self.cache({"sda": parse_smartctl(HDD), "sdb": {}},
                   lambda key, reading: recorded.append((key, reading.get("temp_c"))))
        self.assertEqual(recorded, [("WD-TEST123", 34), ("sdb", None)])

    def test_a_failing_recorder_does_not_end_the_readings(self):
        def broken(key, reading):
            raise OSError("disk full")

        with mock.patch("traceback.print_exc") as report:
            cache = self.cache({"sda": parse_smartctl(HDD)}, broken)
        self.assertEqual(cache.smart("sda")["temp_c"], 34)
        report.assert_called()


class TestEndpoint(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.keys = {"sda": "WD-TEST123"}
        self.port = self.start_server(self.store)

    def start_server(self, store, smart_key=True) -> int:
        handler = type("TestHandler", (MonitoringHandler,), {
            "token": TOKEN, "history": store,
            "smart_key": staticmethod(self.keys.get) if smart_key else None})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def get(self, query, token=TOKEN, port=None):
        connection = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=10)
        self.addCleanup(connection.close)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        connection.request("GET", "/api/v1/smart-history" + query, headers=headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def test_the_client_gets_the_history_of_the_disk_it_asks_for(self):
        self.store.record_smart("WD-TEST123", {"reallocated_sectors": 8.0})
        self.store.record_smart("other", {"reallocated_sectors": 99.0})
        payload = fetch_smart_history("127.0.0.1", self.port, TOKEN, "sda", 7 * DAY)
        index = payload["columns"].index("reallocated_sectors")
        self.assertEqual([row[index] for row in payload["rows"]], [8.0])
        self.assertNotIn("WD-TEST123", json.dumps(payload))

    def test_nothing_comes_without_the_token(self):
        for token in (None, "wrong"):
            with self.subTest(token=token):
                self.assertEqual(self.get("?device=sda&seconds=3600", token),
                                 (401, {"error": "unauthorized"}))
        # Not even whether a disk exists.
        self.assertEqual(self.get("?device=nope&seconds=3600", None)[0], 401)

    def test_a_disk_the_server_does_not_have_is_refused(self):
        status, payload = self.get("?device=sdz&seconds=3600")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)
        with self.assertRaises(ValueError) as refused:
            fetch_smart_history("127.0.0.1", self.port, TOKEN, "sdz", 3600)
        self.assertNotIn("too old", str(refused.exception))

    def test_invalid_queries_are_refused(self):
        for query in ("", "?device=sda", "?seconds=3600", "?device=../x&seconds=3600",
                      "?device=sda&seconds=1", "?device=sda&seconds=3600&device=sdb"):
            with self.subTest(query=query):
                self.assertEqual(self.get(query)[0], 400)

    def test_a_server_without_history_says_so(self):
        for port in (self.start_server(None), self.start_server(self.store, smart_key=False)):
            self.assertEqual(self.get("?device=sda&seconds=3600", port=port)[0], 503)

    def test_an_older_server_is_named_as_such(self):
        class OldHandler(MonitoringHandler):
            token = TOKEN

            def do_GET(self):  # noqa: N802 (HTTP handler override)
                self._send_json({"error": "not found"}, 404)

        server = ThreadingHTTPServer(("127.0.0.1", 0), OldHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with language_override("en"), self.assertRaises(ValueError) as refused:
            fetch_smart_history("127.0.0.1", server.server_address[1], TOKEN, "sda", 3600)
        self.assertIn("too old", str(refused.exception))


class TestAxis(unittest.TestCase):
    def test_values_that_start_near_zero_keep_the_zero(self):
        self.assertEqual(zoomed_axis(0, 8, 4), (0.0, 8))
        self.assertEqual(zoomed_axis(3, 8, 4), (0.0, 8))

    def test_values_that_barely_move_get_an_axis_around_them(self):
        bottom, top = zoomed_axis(21000, 21534, 4)
        self.assertLessEqual(bottom, 21000)
        self.assertGreaterEqual(top, 21534)
        self.assertLess(top - bottom, 2000)
        self.assertEqual(bottom % ((top - bottom) / 4), 0)

    def test_a_value_that_does_not_move_at_all_gets_the_smallest_span(self):
        self.assertEqual(zoomed_axis(1841, 1841, 4), (1841, 1845))


class WidgetTestCase(EnglishTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_for(self, condition, seconds: float = 5.0) -> None:
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(condition())


class TestFold(WidgetTestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = HistoryStore(Path(directory.name) / "history.sqlite3")
        self.addCleanup(self.store.close)
        self.service = SimpleNamespace(store=self.store, recording=True)
        self.settings = SimpleNamespace(smart_details_expanded=False)

    def make(self, settings=None, service=None):
        from widgets.smart_details import SmartDetails

        fold = SmartDetails(self.settings if settings is None else settings,
                            self.service if service is None else service)
        self.addCleanup(fold.deleteLater)
        self.addCleanup(fold.shutdown)
        fold.resize(900, 700)
        fold.show()
        return fold

    def shown_chart(self, fold):
        return next((chart for chart in fold.charts if not chart.isHidden()), None)

    def test_folded_up_it_is_one_line_with_the_verdict(self):
        fold = self.make()
        fold.set_disk("sda", parse_smartctl(HDD))
        self.assertTrue(fold.body.isHidden())
        self.assertEqual(fold.headline_label.text(), "Warning · 11 defective sectors")
        self.assertIn("SMART details", fold.toggle_btn.text())
        self.assertIsNone(fold._loader)
        self.assertEqual(fold.table.rowCount(), 0)

    def test_unfolding_shows_the_values_and_is_remembered(self):
        fold = self.make()
        fold.set_disk("sda", parse_smartctl(HDD))
        changes = []
        fold.expandedChanged.connect(changes.append)
        fold.toggle_btn.click()
        self.assertFalse(fold.body.isHidden())
        self.assertTrue(self.settings.smart_details_expanded)
        self.assertEqual(changes, [True])
        shown = {key.text(): value.text() for key, value in fold._summary_labels
                 if not key.isHidden()}
        self.assertEqual(shown["Defective sectors:"], "11")
        self.assertIn("3,907,029,157", shown["Healthy sectors:"])
        self.assertEqual(fold.table.rowCount(), 8)
        self.assertEqual(fold.table.item(0, 1).text(), "Reallocated Sector Ct")
        self.assertEqual(fold.table.item(0, 5).text(), "8")
        self.assertEqual(fold.table.item(0, 6).text(), "OK")
        self.assertTrue(fold.note_label.isHidden())
        fold.toggle_btn.click()
        self.assertTrue(fold.body.isHidden())
        self.assertFalse(self.settings.smart_details_expanded)

    def test_it_starts_unfolded_when_it_was_left_that_way(self):
        fold = self.make(SimpleNamespace(smart_details_expanded=True))
        self.assertFalse(fold.body.isHidden())

    def test_an_nvme_disk_gets_a_plain_list(self):
        fold = self.make(SimpleNamespace(smart_details_expanded=True))
        fold.set_disk("nvme0n1", parse_smartctl(NVME))
        self.assertTrue(fold.table.isColumnHidden(0))
        self.assertTrue(fold.table.isColumnHidden(4))
        self.assertFalse(fold.table.isColumnHidden(5))
        self.assertEqual(fold.table.horizontalHeaderItem(5).text(), "Value")
        fold.set_disk("sda", parse_smartctl(HDD))
        self.assertFalse(fold.table.isColumnHidden(0))
        self.assertEqual(fold.table.horizontalHeaderItem(5).text(), "Raw value")

    def test_a_failing_attribute_says_so(self):
        answer = {"smart_status": {"passed": False}, "ata_smart_attributes": {"table": [
            attribute(5, "Reallocated_Sector_Ct", 1, 1, 140, 4000, failed="now")]}}
        fold = self.make(SimpleNamespace(smart_details_expanded=True))
        fold.set_disk("sda", parse_smartctl(answer))
        self.assertEqual(fold.table.item(0, 6).text(), "Failing now")
        self.assertTrue(fold.headline_label.text().startswith("Failing"))
        self.assertIn("color", fold.headline_label.styleSheet())

    def test_without_values_it_says_what_to_do(self):
        fold = self.make(SimpleNamespace(smart_details_expanded=True))
        fold.set_disk("sda", {})
        self.assertEqual(fold.headline_label.text(), "Not available")
        self.assertIn("Set up hardware data", fold.note_label.text())
        self.assertTrue(fold.table.isHidden())
        fold.set_disk("sda", {}, ("host", 1, "token"), "needs the setup on the server")
        self.assertEqual(fold.note_label.text(), "needs the setup on the server")

    def test_markup_from_a_server_is_shown_as_text(self):
        from PySide6.QtCore import Qt

        fold = self.make(SimpleNamespace(smart_details_expanded=True))
        fold.set_disk("sda", {"health_passed": True, "attributes": [
            {"id": 1, "name": "<img src=x>", "raw": "<b>1</b>"}]}, ("127.0.0.1", 1, ""))
        self.assertEqual(fold.table.item(0, 1).text(), "<img src=x>")
        for label in (fold.headline_label, fold.note_label, fold.history_label):
            self.assertEqual(label.textFormat(), Qt.PlainText)

    def test_the_history_of_the_disk_is_drawn(self):
        reading = parse_smartctl(HDD)
        now = time.time()
        for day, sectors in ((3, 0.0), (2, 3.0), (1, 8.0)):
            self.store.record_smart("WD-TEST123", {"reallocated_sectors": sectors},
                                    now=now - day * DAY)
        self.store.record_smart("other", {"reallocated_sectors": 500.0}, now=now)
        fold = self.make(SimpleNamespace(smart_details_expanded=True))
        fold.set_disk("sda", reading)
        self.wait_for(lambda: self.shown_chart(fold) is not None)
        chart = self.shown_chart(fold)
        self.assertIs(chart, fold.charts[0])
        self.assertEqual([entry.avg for entry in chart._series], [[0.0, 3.0, 8.0]])
        self.assertTrue(fold.history_label.isHidden())
        # Another value of the same history needs no second request.
        request = fold._request_id
        fold.metric_combo.setCurrentIndex(1)
        self.assertIsNone(self.shown_chart(fold))
        self.assertIn("does not report", fold.history_label.text())
        self.assertEqual(fold._request_id, request)

    def test_a_disk_without_history_says_how_it_gets_one(self):
        fold = self.make(SimpleNamespace(smart_details_expanded=True))
        fold.set_disk("sda", parse_smartctl(HDD))
        self.wait_for(lambda: bool(fold.history_label.text()))
        self.assertIn("once an hour", fold.history_label.text())
        self.assertIsNone(self.shown_chart(fold))

    def test_switched_off_recording_is_mentioned(self):
        self.store.record_smart("WD-TEST123", {"reallocated_sectors": 8.0})
        self.service.recording = False
        fold = self.make(SimpleNamespace(smart_details_expanded=True))
        fold.set_disk("sda", parse_smartctl(HDD))
        self.wait_for(lambda: self.shown_chart(fold) is not None)
        self.assertIn("switched off", fold.history_label.text())

    def test_another_disk_gets_its_own_history(self):
        self.store.record_smart("WD-TEST123", {"reallocated_sectors": 8.0})
        self.store.record_smart("NVME-TEST", {"media_errors": 2.0})
        fold = self.make(SimpleNamespace(smart_details_expanded=True))
        fold.set_disk("sda", parse_smartctl(HDD))
        self.wait_for(lambda: self.shown_chart(fold) is not None)
        fold.set_disk("nvme0n1", parse_smartctl(NVME))
        self.wait_for(lambda: self.shown_chart(fold) is not None
                      and self.shown_chart(fold)._series[0].avg == [2.0])
        self.assertEqual(self.shown_chart(fold)._series[0].label, "Media errors")

    def test_a_servers_disk_is_asked_for_at_the_server(self):
        from widgets import smart_details

        asked = []

        def fetch(host, port, token, device, seconds, timeout):
            asked.append((host, port, token, device, seconds))
            return {"seconds": seconds, "step": HOUR, "now": START,
                    "columns": ["time", "temp_c"], "rows": [[START - HOUR, 30.0], [START, 31.0]]}

        self.store.record_smart("sda", {"temp_c": 99.0})  # this computer's disk of that name
        with mock.patch.object(smart_details, "fetch_smart_history", fetch):
            fold = self.make(SimpleNamespace(smart_details_expanded=True))
            fold.metric_combo.setCurrentIndex(1)
            fold.set_disk("sda", {"temp_c": 31.0}, ("server", 8765, "secret"))
            self.wait_for(lambda: self.shown_chart(fold) is not None)
        self.assertEqual(asked, [("server", 8765, "secret", "sda", 30 * DAY)])
        self.assertEqual(self.shown_chart(fold)._series[0].avg, [30.0, 31.0])

    def test_a_server_that_does_not_answer_is_reported(self):
        from widgets import smart_details

        def fetch(*_args, **_kwargs):
            raise ValueError("The server is too old")

        with mock.patch.object(smart_details, "fetch_smart_history", fetch):
            fold = self.make(SimpleNamespace(smart_details_expanded=True))
            fold.set_disk("sda", {"temp_c": 31.0}, ("server", 8765, "secret"))
            self.wait_for(lambda: bool(fold.history_label.text()))
        self.assertIn("too old", fold.history_label.text())

    def test_without_a_history_file_nothing_is_asked(self):
        fold = self.make(SimpleNamespace(smart_details_expanded=True),
                         SimpleNamespace(store=None, recording=False))
        fold.set_disk("sda", parse_smartctl(HDD))
        self.assertIsNone(fold._loader)
        self.assertIn("can't be used", fold.history_label.text())

    def test_the_same_reading_again_changes_nothing(self):
        fold = self.make(SimpleNamespace(smart_details_expanded=True))
        fold.set_disk("sda", parse_smartctl(HDD))
        self.wait_for(lambda: fold._loader is None)
        request = fold._request_id
        with mock.patch.object(fold, "_show_values") as show:
            fold.set_disk("sda", parse_smartctl(HDD))
        show.assert_not_called()
        self.assertEqual(fold._request_id, request)


LOCAL_DISKS = [
    {"device": "sda", "model": "Local HDD", "kind": "HDD", "interface": "SATA",
     "used_bytes": 0, "total_bytes": 2000 * 1024 ** 3, "temp_c": 29.0, "mountpoints": ["/"]},
    {"device": "nvme0n1", "model": "Local NVMe", "kind": "SSD", "interface": "NVMe",
     "used_bytes": 0, "total_bytes": 1000 * 1024 ** 3, "temp_c": None, "mountpoints": []},
]


class TestPerformancePage(WidgetTestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = HistoryStore(Path(directory.name) / "history.sqlite3")
        self.addCleanup(self.store.close)
        self.service = SimpleNamespace(store=self.store, recording=True)

    def make_page(self, **arguments):
        from pages import performance_page

        with mock.patch.object(system_info, "list_gpus", return_value=[]), \
                mock.patch.object(system_info, "GpuSystemMonitor", FakeMonitor), \
                mock.patch.object(performance_page, "list_physical_disks",
                                  return_value=[dict(disk) for disk in LOCAL_DISKS]):
            page = performance_page.PerformancePage(**arguments)
        page.shutdown()
        self.addCleanup(page.deleteLater)
        return page

    def test_the_fold_belongs_to_the_disks(self):
        page = self.make_page()
        self.assertTrue(page.smart_details.isHidden())
        page._on_smart_disk_snapshot_ready({"sda": parse_smartctl(HDD),
                                            "nvme0n1": parse_smartctl(NVME)})
        page._select("disk:sda")
        self.assertFalse(page.smart_details.isHidden())
        self.assertEqual(page.smart_details.headline_label.text(),
                         "Warning · 11 defective sectors")
        page._select("disk:nvme0n1")
        self.assertIn("7 % life used", page.smart_details.headline_label.text())
        for key in ("cpu", "memory", "network"):
            page._select(key)
            self.assertTrue(page.smart_details.isHidden(), key)

    def test_a_new_reading_reaches_the_open_fold(self):
        page = self.make_page()
        page._select("disk:sda")
        self.assertEqual(page.smart_details.headline_label.text(), "Not available")
        page._on_smart_disk_snapshot_ready({"sda": parse_smartctl(HDD)})
        page._tick()
        self.assertEqual(page.smart_details.headline_label.text(),
                         "Warning · 11 defective sectors")

    def test_the_graph_keeps_its_height_above_the_unfolded_details(self):
        page = self.make_page()
        page._select("disk:sda")
        self.assertEqual(page.detail_stack.minimumHeight(), 0)
        page.smart_details.set_expanded(True)
        self.assertGreater(page.detail_stack.minimumHeight(), 100)
        page._select("cpu")
        self.assertEqual(page.detail_stack.minimumHeight(), 0)
        page._select("disk:sda")
        self.assertGreater(page.detail_stack.minimumHeight(), 100)
        page.smart_details.set_expanded(False)
        self.assertEqual(page.detail_stack.minimumHeight(), 0)

    def test_readings_are_recorded_under_the_serial_number(self):
        page = self.make_page(history=self.service)
        page._on_smart_disk_snapshot_ready({"sda": parse_smartctl(HDD), "nvme0n1": {}})
        payload = self.store.query_smart("WD-TEST123", 7 * DAY)
        index = payload["columns"].index("reallocated_sectors")
        self.assertEqual([row[index] for row in payload["rows"]], [8.0])
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM smart").fetchone()[0], 1)

    def test_nothing_is_recorded_while_recording_is_switched_off(self):
        self.service.recording = False
        page = self.make_page(history=self.service)
        page._on_smart_disk_snapshot_ready({"sda": parse_smartctl(HDD)})
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM smart").fetchone()[0], 0)

    def test_a_history_file_that_fails_does_not_stop_the_page(self):
        page = self.make_page(history=self.service)
        self.store.close()
        page._on_smart_disk_snapshot_ready({"sda": parse_smartctl(HDD)})
        self.assertEqual(page._smart_disk_stats["sda"]["reallocated_sectors"], 8)

    def test_the_kernels_temperature_stands_in_for_a_missing_smart_one(self):
        page = self.make_page()
        reading = parse_smartctl(HDD)
        reading["temp_c"] = None
        page._on_smart_disk_snapshot_ready({"sda": reading})
        page._tick()
        self.assertIn("Temperature: 29°C", page._last_text["disk:sda"])

    def test_a_servers_disk_shows_the_servers_values(self):
        page = self.make_page(history=self.service)
        page._on_smart_disk_snapshot_ready({"sda": parse_smartctl(HDD)})
        page.set_remote_connection(True, "server", 8765, "secret")
        page._remote_worker.stop()
        remote = parse_smartctl(NVME)
        remote.pop("serial")
        page._on_remote_snapshot_ready({
            "system": system_info.system_snapshot(),
            "disks": [{"device": "sda", "model": "Server disk", "kind": "SSD",
                       "interface": "NVMe", "used_bytes": 1, "total_bytes": 2,
                       "mountpoints": ["/"], "smart": remote}],
            "disk_io": {}, "hardware_ready": True,
        })
        page._select("disk:sda")
        fold = page.smart_details
        self.assertIn("7 % life used", fold.headline_label.text())
        self.assertEqual(fold._source, ("remote", ("server", 8765, "secret"), "sda"))
        # Garbage in place of the values is shown as nothing, not raised.
        page._remote_snapshot["disks"][0]["smart"] = "broken"
        page._tick()
        self.assertEqual(fold.headline_label.text(), "Not available")
        page._remote_snapshot["hardware_ready"] = False
        page._tick()
        self.assertIn("on the server", fold._hint)
        # Back on this computer the fold shows its own disk again.
        page.set_remote_connection(False, "", 0, "")
        page._select("disk:sda")
        self.assertEqual(fold.headline_label.text(), "Warning · 11 defective sectors")
        self.assertEqual(fold._source, ("local", self.store, "WD-TEST123"))


if __name__ == "__main__":
    unittest.main()

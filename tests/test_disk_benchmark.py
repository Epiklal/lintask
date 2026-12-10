"""The CrystalDiskMark-style disk benchmark: which fio jobs it starts, how it picks the
best run and what it reports. fio itself is a stub, so the tests take no disk time.
"""
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def fio_output(side: str, bw_bytes: float, iops: float = 1000.0, lat_ns: float = 50_000.0,
               warning: str = "") -> str:
    empty = {"bw_bytes": 0, "iops": 0, "lat_ns": {"mean": 0}}
    job = {"error": 0, "read": dict(empty), "write": dict(empty)}
    job[side] = {"bw_bytes": bw_bytes, "iops": iops, "lat_ns": {"mean": lat_ns}}
    return warning + json.dumps({"jobs": [job]})


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "PySide6 fehlt")
class TestDiskBenchmark(unittest.TestCase):
    def setUp(self):
        from app.i18n import language_override

        override = language_override("en")
        override.__enter__()
        self.addCleanup(override.__exit__, None, None, None)
        self.directory = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.directory, ignore_errors=True))
        self.commands = []

    def run_disk(self, fio, runs=2, size_mib=256, direct=True):
        from pages import benchmarks_page

        worker = benchmarks_page.BenchmarkWorker(
            ["disk"], 1, 1, 100, self.directory, disk_size_mib=size_mib, disk_runs=runs)
        emitted = []
        worker.resultReady.connect(lambda *row: emitted.append(row))

        def run_command(command, timeout, **_):
            self.commands.append(command)
            if command[:2] == ["fio", "--enghelp"]:
                return subprocess.CompletedProcess(command, 0, "Available IO engines:\n\tpsync\n"
                                                   "\tlibaio\n\tio_uring\n", "")
            return subprocess.CompletedProcess(command, 0, fio(command), "")

        with mock.patch.object(worker, "_run_command", side_effect=run_command), \
                mock.patch.object(benchmarks_page, "supports_direct_io", return_value=direct):
            summary = worker._run_disk()
        return worker, summary, emitted

    @staticmethod
    def option(command, name):
        return next(part.split("=", 1)[1] for part in command if part.startswith(f"--{name}="))

    def test_crystaldiskmark_profile(self):
        def fio(command):
            rw = self.option(command, "rw")
            return fio_output("write" if "write" in rw else "read", 1_000_000_000)

        worker, _, _ = self.run_disk(fio, runs=1)
        jobs = [(self.option(c, "rw"), self.option(c, "bs"), self.option(c, "iodepth"))
                for c in self.commands if "--time_based" in c]
        self.assertEqual(jobs, [
            ("read", "1M", "8"), ("read", "1M", "1"), ("randread", "4k", "32"),
            ("randread", "4k", "1"), ("write", "1M", "8"), ("write", "1M", "1"),
            ("randwrite", "4k", "32"), ("randwrite", "4k", "1"),
        ])
        self.assertEqual([row[0] for row in worker.disk_rows], [
            "SEQ1M Q8T1 Read", "SEQ1M Q1T1 Read", "RND4K Q32T1 Read", "RND4K Q1T1 Read",
            "SEQ1M Q8T1 Write", "SEQ1M Q1T1 Write", "RND4K Q32T1 Write", "RND4K Q1T1 Write",
        ])
        for command in self.commands[1:]:
            self.assertEqual(self.option(command, "ioengine"), "libaio")
            self.assertEqual(self.option(command, "direct"), "1")
            self.assertEqual(self.option(command, "size"), "256M")
            self.assertEqual(self.option(command, "numjobs"), "1")
            self.assertNotIn("--end_fsync=1", command)

    def test_test_file_is_written_before_the_reads(self):
        worker, _, _ = self.run_disk(lambda c: fio_output(
            "write" if "write" in self.option(c, "rw") else "read", 1e9), runs=1)
        prepare = self.commands[1]
        self.assertEqual(self.option(prepare, "rw"), "write")
        self.assertNotIn("--time_based", prepare)
        files = {self.option(c, "filename") for c in self.commands[1:]}
        self.assertEqual(len(files), 1)
        self.assertTrue(files.pop().startswith(self.directory))
        self.assertEqual(os.listdir(self.directory), [])  # the test file is gone again

    def test_best_run_counts_in_decimal_megabytes(self):
        speeds = iter([2_000_000_000, 3_512_430_000, 1_000_000_000] * 8)

        def fio(command):
            rw = self.option(command, "rw")
            side = "write" if "write" in rw else "read"
            if "--time_based" not in command:
                return fio_output(side, 1)
            return fio_output(side, next(speeds), iops=200_193.4, lat_ns=159_500)

        worker, summary, _ = self.run_disk(fio, runs=3)
        self.assertEqual(worker.disk_rows[0], (
            "SEQ1M Q8T1 Read", "3512.43 MB/s", "200193 IOPS, 159.50 µs average latency"))
        self.assertEqual(summary[0], "3512.43 / 3512.43 MB/s")
        self.assertIn("best of 3 × 5 s", summary[1])
        self.assertIn("libaio, direct I/O", summary[1])

    def test_progress_shows_the_run(self):
        _, _, emitted = self.run_disk(lambda c: fio_output(
            "write" if "write" in self.option(c, "rw") else "read", 1e9), runs=2)
        self.assertIn(("SEQ1M Q8T1 Read", "Running", "Run 2 of 2"), emitted)
        self.assertIn(("Disk", "Running", "Writing the 256 MiB test file"), emitted)

    def test_without_direct_io_writes_are_synced(self):
        self.run_disk(lambda c: fio_output(
            "write" if "write" in self.option(c, "rw") else "read", 1e9), runs=1, direct=False)
        for command in self.commands[1:]:
            self.assertEqual(self.option(command, "direct"), "0")
            self.assertEqual("--end_fsync=1" in command, "write" in self.option(command, "rw"))

    def test_failed_test_is_marked_and_raised(self):
        def fio(command):
            if self.option(command, "rw") == "randread":
                return json.dumps({"jobs": [{"error": 22}]})
            return fio_output("write" if "write" in self.option(command, "rw") else "read", 1e9)

        with self.assertRaisesRegex(ValueError, "error 22"):
            self.run_disk(fio, runs=1)

    def test_not_enough_free_space(self):
        from pages import benchmarks_page

        usage = mock.Mock(free=100 * 1024 ** 2)
        with mock.patch.object(benchmarks_page.shutil, "disk_usage", return_value=usage), \
                self.assertRaisesRegex(ValueError, "Not enough free space"):
            self.run_disk(lambda c: "", runs=1)
        self.assertEqual(self.commands, [])


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "PySide6 fehlt")
class TestFioJson(unittest.TestCase):
    def test_warning_before_the_json(self):
        from pages.benchmarks_page import parse_fio_json

        job = parse_fio_json(fio_output("read", 5, warning="fio: note: something\n"))
        self.assertEqual(job["read"]["bw_bytes"], 5)

    def test_no_json(self):
        from pages.benchmarks_page import parse_fio_json

        with self.assertRaises(ValueError):
            parse_fio_json("fio: engine libaio not loadable\n")


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "PySide6 fehlt")
class TestRemoteDiskRows(unittest.TestCase):
    def test_rows_from_the_server_are_shown(self):
        from app.remote_client import RemoteBenchmarkWorker

        worker = RemoteBenchmarkWorker("127.0.0.1", 1, "token", ["disk"], 1, 1, 100, None,
                                       disk_size_mib=512, disk_runs=3)
        self.assertEqual((worker.options["disk_size_mib"], worker.options["disk_runs"]), (512, 3))
        emitted = []
        worker.resultReady.connect(lambda *row: emitted.append(row))
        response = {"result": "1 / 2 MB/s", "details": "summary",
                    "rows": [["SEQ1M Q8T1 Read", "1.00 MB/s", "x"], "broken", [1, 2]]}
        with mock.patch.object(worker, "_post", return_value=response) as post:
            worker.run()
        self.assertGreater(post.call_args.args[1], 360)
        self.assertEqual(emitted[1:], [("SEQ1M Q8T1 Read", "1.00 MB/s", "x"),
                                       (emitted[0][0], "1 / 2 MB/s", "summary")])


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "PySide6 fehlt")
class TestRemoteBenchmarkErrors(unittest.TestCase):
    def run_worker(self, kinds, post):
        from app.remote_client import RemoteBenchmarkWorker

        worker = RemoteBenchmarkWorker("127.0.0.1", 1, "token", kinds, 1, 1, 100, None)
        emitted = []
        worker.resultReady.connect(lambda *row: emitted.append(row))
        with mock.patch.object(worker, "_post", side_effect=post):
            worker.run()
        return emitted

    @staticmethod
    def http_error(code, message):
        import urllib.error
        return urllib.error.HTTPError("http://x", code, "", {},
                                      io.BytesIO(json.dumps({"error": message}).encode()))

    def test_a_failed_test_ends_up_in_its_own_row_and_the_next_ones_run(self):
        answers = [self.http_error(400, "boom"), {"result": "Score 1", "details": "glmark2"}]

        def post(body, timeout):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        emitted = self.run_worker(["cpu", "gpu"], post)
        from app.i18n import tr

        self.assertEqual([row[1:] for row in emitted[1::2]],
                         [(tr("Failed"), "boom"), ("Score 1", "glmark2")])
        self.assertEqual(emitted[0][0], emitted[1][0])

    def test_an_unreachable_server_stops_after_the_first_test(self):
        emitted = self.run_worker(["cpu", "gpu"], OSError("refused"))
        self.assertEqual(len(emitted), 2)
        self.assertEqual((emitted[1][0], emitted[1][2]), (emitted[0][0], "refused"))


if __name__ == "__main__":
    unittest.main()

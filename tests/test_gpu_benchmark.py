"""The GPU benchmark: glmark2 where there is a display, vkmark on a server without one.
Both tools are stubs, so the tests take no GPU time."""
import importlib.util
import os
import subprocess
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

GLMARK2_OK = "    GL_RENDERER:    Test GPU\n                                  glmark2 Score: 2729 \n"
VKMARK_OK = ("    Device Name:    NVIDIA GeForce RTX 3080\n"
             "[vertex] device-local=true: FPS: 9000 FrameTime: 0.111 ms\n"
             "                                   vkmark Score: 8123\n")


def completed(stdout="", stderr="", code=0):
    return subprocess.CompletedProcess([], code, stdout, stderr)


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "PySide6 fehlt")
class TestGpuBenchmark(unittest.TestCase):
    def setUp(self):
        from app.i18n import language_override

        override = language_override("en")
        override.__enter__()
        self.addCleanup(override.__exit__, None, None, None)

    def environment(self, display, installed):
        from pages import benchmarks_page

        # An empty variable counts as unset, like on a server started by systemd.
        env = {"DISPLAY": ":0" if display else "", "WAYLAND_DISPLAY": ""}
        patches = [
            mock.patch.dict(os.environ, env),
            mock.patch.object(benchmarks_page.shutil, "which",
                              lambda tool: f"/usr/bin/{tool}" if tool in installed else None),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return benchmarks_page

    def run_gpu(self, answers):
        from pages import benchmarks_page

        worker = benchmarks_page.BenchmarkWorker(["gpu"], 1, 1, 100, None)
        commands = []

        def run_command(command, timeout, check=False):
            commands.append(command[0])
            return answers[command[0]]

        with mock.patch.object(worker, "_run_command", side_effect=run_command):
            return worker._run_gpu(), commands

    def test_glmark2_with_a_display(self):
        self.environment(True, {"glmark2", "vkmark"})
        result, commands = self.run_gpu({"glmark2": completed(GLMARK2_OK)})
        self.assertEqual(result, ("Score 2729", "glmark2 offscreen, Refract scene"))
        self.assertEqual(commands, ["glmark2"])

    def test_vkmark_without_a_display(self):
        self.environment(False, {"glmark2", "vkmark"})
        result, commands = self.run_gpu({"vkmark": completed(VKMARK_OK)})
        self.assertEqual(result, ("Score 8123", "vkmark headless (Vulkan), all scenes, "
                                                "NVIDIA GeForce RTX 3080"))
        self.assertEqual(commands, ["vkmark"])

    def test_vkmark_when_glmark2_cannot_draw(self):
        self.environment(True, {"glmark2", "vkmark"})
        result, commands = self.run_gpu({
            "glmark2": completed(stderr="Error: main: Could not initialize canvas\n"),
            "vkmark": completed(VKMARK_OK)})
        self.assertEqual(result[0], "Score 8123")
        self.assertEqual(commands, ["glmark2", "vkmark"])

    def test_the_tools_message_is_shown_when_nothing_works(self):
        self.environment(True, {"glmark2"})
        with self.assertRaisesRegex(ValueError, "Could not initialize canvas"):
            self.run_gpu({"glmark2": completed(stderr="Error: main: Could not initialize canvas\n")})

    def test_missing_tool_names_the_one_that_helps(self):
        page = self.environment(False, {"glmark2"})
        self.assertEqual(page.BenchmarkWorker.missing_tool("gpu"), "vkmark")
        page = self.environment(True, set())
        self.assertEqual(page.BenchmarkWorker.missing_tool("gpu"), "glmark2")
        page = self.environment(True, {"vkmark"})
        self.assertIsNone(page.BenchmarkWorker.missing_tool("gpu"))


if __name__ == "__main__":
    unittest.main()

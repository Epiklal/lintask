""""Share this PC": the window runs the monitoring server as a process of its own.

A process and not a thread, so that collecting the data for another computer never slows
down the window. It runs as the logged-in user without sudo or systemd, ends with the
window and reads the history the window records.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from app.i18n import current_language, tr
from app.remote_server import READY_LINE, TOKEN_ENV, local_ip

_MAIN = Path(__file__).resolve().parents[1] / "main.py"
# A server that ran this long and then ended is started again; one that ends sooner
# would only end again (e.g. port in use), so its error is shown instead.
RESTART_AFTER_SECONDS = 30
RESTART_DELAY_MS = 5000
STOP_TIMEOUT_MS = 3000


def server_command(port: int) -> list[str]:
    """The same Python with the same isolation flags (the bundles use -E -s)."""
    flags = []
    if sys.flags.ignore_environment:
        flags.append("-E")
    if sys.flags.no_user_site:
        flags.append("-s")
    return [sys.executable, *flags, str(_MAIN), "--server", "--managed", "--port", str(port)]


class ShareServer(QObject):
    """Starts, watches and stops the server. stateChanged follows every change of
    `state` ("stopped", "starting", "running" or "failed") and `error`."""

    stateChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.state = "stopped"
        self.error = ""
        self.port = 0
        self._code = ""
        self._process: QProcess | None = None
        self._stopping = False
        self._stderr_tail = ""
        self._output = ""
        self._ready_since = 0.0
        self._restart_timer = QTimer(self)
        self._restart_timer.setSingleShot(True)
        self._restart_timer.timeout.connect(self._launch)

    @property
    def address(self) -> str:
        return local_ip()

    def start(self, port: int, code: str) -> None:
        """Starts the server, or restarts it with a new port or code."""
        self.stop()
        self.port = port
        self._code = code
        self._launch()

    def stop(self) -> None:
        self._restart_timer.stop()
        process = self._process
        if process is not None:
            self._stopping = True
            if process.state() != QProcess.NotRunning:
                process.terminate()
                if not process.waitForFinished(STOP_TIMEOUT_MS):
                    process.kill()
                    process.waitForFinished(1000)
            process.deleteLater()
            self._process = None
            self._stopping = False
        self._set_state("stopped")

    def _launch(self) -> None:
        process = QProcess(self)
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert(TOKEN_ENV, self._code)
        # Messages of the server in the language of the window.
        environment.insert("LANGUAGE", current_language())
        process.setProcessEnvironment(environment)
        process.readyReadStandardOutput.connect(self._read_output)
        process.readyReadStandardError.connect(self._read_errors)
        process.finished.connect(self._on_finished)
        process.errorOccurred.connect(self._on_process_error)
        self._process = process
        self._stderr_tail = ""
        self._output = ""
        self._set_state("starting")
        command = server_command(self.port)
        process.start(command[0], command[1:])

    def _read_output(self) -> None:
        if self._process is None:
            return
        self._output += bytes(self._process.readAllStandardOutput()).decode("utf-8", "replace")
        if self.state == "starting" and READY_LINE in self._output:
            self._output = ""
            self._ready_since = time.monotonic()
            self._set_state("running")
        # Only the ready line matters; the rest is the same text as in a terminal.
        self._output = self._output[-len(READY_LINE) * 4:]

    def _read_errors(self) -> None:
        if self._process is None:
            return
        text = bytes(self._process.readAllStandardError()).decode("utf-8", "replace")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if lines:
            self._stderr_tail = lines[-1]

    def _on_process_error(self, error) -> None:
        if error == QProcess.FailedToStart and not self._stopping:
            self._fail(tr("The server could not be started: {error}",
                          error=self._process.errorString() if self._process else error))

    def _on_finished(self, exit_code: int, _exit_status) -> None:
        if self._stopping or self._process is None:
            return
        self._read_errors()
        was_running = self.state == "running"
        self._process.deleteLater()
        self._process = None
        if was_running and time.monotonic() - self._ready_since >= RESTART_AFTER_SECONDS:
            self._set_state("starting")
            self._restart_timer.start(RESTART_DELAY_MS)
            return
        self._fail(self._stderr_tail or tr("The server stopped unexpectedly (exit code {code}).",
                                           code=exit_code))

    def _fail(self, message: str) -> None:
        self.error = message
        self.state = "failed"
        self.stateChanged.emit()

    def _set_state(self, state: str) -> None:
        if state != "failed":
            self.error = ""
        if state != self.state:
            self.state = state
            self.stateChanged.emit()

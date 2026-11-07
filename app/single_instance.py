"""Only one Lintask per user: a second start brings up the window of the running one.

The first start holds a lock file and listens on a Unix socket, both in
$XDG_RUNTIME_DIR. A later start finds the lock taken, asks the running Lintask
through the socket to show its window and ends. A start with --tray (the login
autostart) only ends, since Lintask is already in the panel. Two Lintasks would
sample the whole system twice and both record into the same history.

The lock is what decides, not the socket: two starts at the same moment cannot
both become the first, and the lock of a crashed Lintask is taken over (QLockFile
sees that its process is gone). Plain Python sockets instead of QtNetwork, which
distributions package separately and Lintask does not depend on."""

from __future__ import annotations

import hashlib
import os
import socket
import stat
import tempfile
import time

from PySide6.QtCore import QLockFile, QObject, QSocketNotifier, Signal

SHOW = b"show"
# Wayland only lets a window take the focus with the token of the click that
# started the program. The second start gets it, so it hands it over.
TOKEN_VARIABLE = "XDG_ACTIVATION_TOKEN"
# How long a second start waits for the first one, which may still be starting up.
_CONNECT_SECONDS = 3.0
# Reading a message blocks the GUI thread: a client that sends nothing is dropped soon.
_READ_SECONDS = 0.5
_MESSAGE_LIMIT = 4096
_SOCKET_PATH_MAX = 108  # sun_path of struct sockaddr_un on Linux, with the closing 0


def runtime_dir() -> str:
    directory = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if directory and os.path.isabs(directory) and os.path.isdir(directory):
        return directory
    return os.path.join(tempfile.gettempdir(), f"lintask-{os.getuid()}")


def _private_dir(directory: str) -> bool:
    """True when `directory` exists (or was made) and only this user can get into it:
    otherwise another user could take the lock or answer in place of Lintask."""
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        info = os.stat(directory)
    except OSError:
        return False
    return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077)


def _socket_path(directory: str) -> str:
    """lintask.socket in `directory`; when that path is too long for a Unix socket
    (108 bytes on Linux), a short one in a private folder in /tmp named after `directory`."""
    path = os.path.join(directory, "lintask.socket")
    if len(os.fsencode(path)) < _SOCKET_PATH_MAX:
        return path
    short_dir = os.path.join(tempfile.gettempdir(), f"lintask-{os.getuid()}")
    if not _private_dir(short_dir):
        return path  # bind() fails; this Lintask then runs without answering
    name = hashlib.sha256(os.fsencode(directory)).hexdigest()[:16]
    return os.path.join(short_dir, f"{name}.socket")


class SingleInstance(QObject):
    """showRequested(token) fires in the first Lintask when another one is started;
    token is the Wayland activation token of that start, or ""."""

    showRequested = Signal(str)

    def __init__(self, directory: str | None = None, parent=None):
        super().__init__(parent)
        self._directory = directory or runtime_dir()
        self._usable = _private_dir(self._directory)
        self._lock = QLockFile(os.path.join(self._directory, "lintask.lock"))
        # Never stale by age: only a lock whose process has ended is taken over.
        self._lock.setStaleLockTime(0)
        self.socket_path = _socket_path(self._directory) if self._usable else ""
        self._server: socket.socket | None = None
        self._notifier: QSocketNotifier | None = None

    def acquire(self) -> bool:
        """True when this is the first Lintask; it then answers later starts.
        Also True when no private place for the lock exists: then nothing is checked."""
        if not self._usable:
            return True
        if not self._lock.tryLock(0):
            return False
        try:
            self._listen()
        except OSError:
            # Without the socket this Lintask still runs; later starts then wait in vain.
            self._close_server()
        return True

    def release(self) -> None:
        if self._server is not None:
            self._close_server()
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass
        if self._lock.isLocked():
            self._lock.unlock()

    def ask_running_to_show(self) -> bool:
        """Asks the first Lintask to show its window; False when it does not answer."""
        token = os.environ.get(TOKEN_VARIABLE, "")
        message = SHOW + (b" " + token.encode() if token else b"") + b"\n"
        deadline = time.monotonic() + _CONNECT_SECONDS
        while True:
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(_CONNECT_SECONDS)
                    client.connect(self.socket_path)
                    client.sendall(message)
                return True
            except OSError:
                # Not listening yet: the first Lintask holds the lock but is still starting.
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.1)

    def _listen(self) -> None:
        # A socket file left behind by a crashed Lintask would block bind().
        try:
            os.unlink(self.socket_path)
        except FileNotFoundError:
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server = server
        server.bind(self.socket_path)
        os.chmod(self.socket_path, 0o600)
        server.listen(4)
        server.setblocking(False)
        self._notifier = QSocketNotifier(server.fileno(), QSocketNotifier.Type.Read, self)
        self._notifier.activated.connect(self._accept)

    def _close_server(self) -> None:
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier.deleteLater()
            self._notifier = None
        if self._server is not None:
            self._server.close()
            self._server = None

    def _accept(self, *_args) -> None:
        if self._server is None:
            return
        try:
            connection, _ = self._server.accept()
        except OSError:  # BlockingIOError: the client gave up already
            return
        with connection:
            connection.settimeout(_READ_SECONDS)
            data = b""
            try:
                while b"\n" not in data and len(data) < _MESSAGE_LIMIT:
                    chunk = connection.recv(_MESSAGE_LIMIT)
                    if not chunk:
                        break
                    data += chunk
            except OSError:
                return
        command, _, token = data.split(b"\n", 1)[0].strip().partition(b" ")
        if command == SHOW:
            self.showRequested.emit(token.decode(errors="replace"))

#!/usr/bin/env python3
"""Entry point for Lintask."""
import faulthandler
import os
import signal
import sys

from app.i18n import tr
from app.remote_server import server_from_args


def _enable_stack_dumps() -> None:
    """`kill -USR1 <pid>` appends a traceback of every thread to the log file,
    e.g. to see where a frozen GUI thread is stuck."""
    cache_dir = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    log_dir = os.path.join(cache_dir, "Lintask")
    try:
        os.makedirs(log_dir, exist_ok=True)
        # faulthandler writes to the raw fd, so the file must stay open for the whole run.
        log_file = open(os.path.join(log_dir, "stacktrace.log"), "a", encoding="utf-8")
    except OSError:
        log_file = sys.stderr
    faulthandler.register(signal.SIGUSR1, file=log_file, all_threads=True)


def main() -> int:
    _enable_stack_dumps()
    if "--setup-hardware" in sys.argv[1:]:
        # For a server without a desktop, where the button in the settings is out of reach.
        from app.hardware_setup import run_setup_from_cli
        return run_setup_from_cli()
    if "--cpu-report" in sys.argv[1:]:
        # Where the CPU time goes on this computer, for a bug report about high CPU use.
        from app.cpu_report import run_report
        return run_report()
    if "--cpu-report-tabs" in sys.argv[1:]:
        from app.cpu_report import run_tabs
        return run_tabs()
    if "--server" in sys.argv[1:]:
        server_args = [arg for arg in sys.argv[1:] if arg != "--server"]
        server_from_args(server_args)
        return 0
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError as error:
        # PySide6 can be present while the system libraries Qt needs are not.
        print(tr("Lintask cannot start because Qt could not be loaded: {error}", error=error),
              file=sys.stderr)
        print(tr("Installed from Git: run ./install.sh again. "
                 "Installed as a package: reinstall the package."), file=sys.stderr)
        return 1
    from app import ui_scale
    from app.main_window import MainWindow
    from app.settings import Settings
    from app.single_instance import SingleInstance

    # --tray starts with only the panel icon, e.g. from a desktop autostart entry.
    start_in_tray = "--tray" in sys.argv[1:]
    ui_scale.apply(Settings().ui_scale)
    app = QApplication(sys.argv)
    app.setApplicationName("Lintask")
    # Matches lintask.desktop so the panel shows the right icon/name.
    app.setDesktopFileName("lintask")
    instance = SingleInstance()
    if not instance.acquire():
        if start_in_tray or instance.ask_running_to_show():
            return 0  # the running Lintask is in the panel or shows its window now
        # The running Lintask does not answer (hung?): better a second one than none.
        print(tr("Lintask is already running but does not respond; starting another one."),
              file=sys.stderr)
    window = MainWindow(start_in_tray=start_in_tray)
    instance.showRequested.connect(window.show_from_second_start)
    app.aboutToQuit.connect(instance.release)
    if not window.started_in_tray:
        window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

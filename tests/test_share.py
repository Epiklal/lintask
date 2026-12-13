""""Share this PC": access codes, finding servers in the network and the server process
the window starts. The process test starts the real server on a loopback-reachable port.
"""
import contextlib
import http.client
import io
import json
import os
import socket
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from app import discovery, remote_server  # noqa: E402
from app.discovery import (  # noqa: E402
    REQUEST_SIZE,
    DiscoveryResponder,
    answer_packet,
    discover_servers,
    parse_answer,
    request_packet,
)
from app.remote_server import (  # noqa: E402
    ACCESS_CODE_ALPHABET,
    ACCESS_CODE_LENGTH,
    MonitoringHandler,
    format_access_code,
    new_access_code,
    normalize_access_code,
)
from app.settings import Settings  # noqa: E402
from app.share_server import ShareServer, server_command  # noqa: E402

TOKEN_ENV = "LINTASK_SERVER_TOKEN"


def _free_port() -> int:
    """A port that is free for TCP and UDP alike."""
    while True:
        with socket.socket() as tcp:
            tcp.bind(("127.0.0.1", 0))
            port = tcp.getsockname()[1]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            try:
                udp.bind(("", port))
            except OSError:
                continue
        return port


class TestAccessCodes(unittest.TestCase):
    def test_new_codes_are_long_random_and_unambiguous(self):
        codes = {new_access_code() for _ in range(50)}
        self.assertEqual(len(codes), 50)
        for code in codes:
            self.assertEqual(len(code), ACCESS_CODE_LENGTH)
            self.assertTrue(set(code) <= set(ACCESS_CODE_ALPHABET))
        self.assertFalse(set("01IO") & set(ACCESS_CODE_ALPHABET))

    def test_formatted_in_groups_of_four(self):
        self.assertEqual(format_access_code("ABCDEFGHJKLMNPQR"), "ABCD-EFGH-JKLM-NPQR")

    def test_typed_codes_are_normalized(self):
        for typed in ("abcd-efgh-jklm-npqr", " ABCD EFGH JKLM NPQR ", "ABCDEFGHJKLMNPQR"):
            self.assertEqual(normalize_access_code(typed), "ABCDEFGHJKLMNPQR")

    def _authorized(self, handler_class, supplied: str) -> bool:
        handler = handler_class.__new__(handler_class)
        handler.headers = {"Authorization": supplied}
        return handler._authorized()

    def test_server_of_the_window_accepts_the_code_as_typed(self):
        handler = type("Handler", (MonitoringHandler,),
                       {"token": "ABCDEFGHJKLMNPQR", "accept_codes": True})
        self.assertTrue(self._authorized(handler, "Bearer abcd-efgh-jklm-npqr"))
        self.assertTrue(self._authorized(handler, "Bearer ABCDEFGHJKLMNPQR"))
        self.assertFalse(self._authorized(handler, "Bearer abcd-efgh-jklm-npqx"))
        self.assertFalse(self._authorized(handler, "abcd-efgh-jklm-npqr"))

    def test_other_servers_compare_the_token_exactly(self):
        handler = type("Handler", (MonitoringHandler,), {"token": "ABCDEFGHJKLMNPQR"})
        self.assertFalse(self._authorized(handler, "Bearer abcd-efgh-jklm-npqr"))
        self.assertTrue(self._authorized(handler, "Bearer ABCDEFGHJKLMNPQR"))


class TestArguments(unittest.TestCase):
    def setUp(self):
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(TOKEN_ENV, None)

    def started_with(self, *argv):
        with mock.patch.object(remote_server, "run_server") as run_server:
            remote_server.server_from_args(list(argv))
        return run_server.call_args

    def test_discovery_is_on_by_default(self):
        call = self.started_with()
        self.assertTrue(call.kwargs["discovery"])
        self.assertFalse(call.kwargs["managed"])

    def test_no_discovery(self):
        self.assertFalse(self.started_with("--no-discovery").kwargs["discovery"])

    def test_managed_server_uses_the_normalized_code_and_hides_it(self):
        os.environ[TOKEN_ENV] = "abcd-efgh-jklm-npqr"
        call = self.started_with("--managed")
        self.assertEqual(call.args[2], "ABCDEFGHJKLMNPQR")
        self.assertTrue(call.kwargs["managed"])
        self.assertFalse(call.kwargs["show_token"])

    def test_managed_server_needs_a_code(self):
        with mock.patch.object(remote_server, "run_server") as run_server, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            remote_server.server_from_args(["--managed"])
        run_server.assert_not_called()


class TestDiscoveryPackets(unittest.TestCase):
    def test_answer_is_never_longer_than_the_question(self):
        answer = answer_packet("x" * 500, 8765, request_packet())
        self.assertIsNotNone(answer)
        self.assertLessEqual(len(answer), REQUEST_SIZE)
        self.assertEqual(json.loads(answer)["name"], "x" * 64)

    def test_short_or_foreign_questions_get_no_answer(self):
        self.assertIsNone(answer_packet("pc", 8765, discovery.MAGIC))
        self.assertIsNone(answer_packet("pc", 8765, b"x" * REQUEST_SIZE))

    def test_answer_is_parsed(self):
        answer = answer_packet("ketchuppc", 8765, request_packet())
        self.assertEqual(parse_answer(answer, "192.168.1.5"),
                         {"name": "ketchuppc", "host": "192.168.1.5", "port": 8765})

    def test_invalid_answers_are_ignored(self):
        for data in (b"", b"not json", b"[]", b'"text"',
                     b'{"service":"other","name":"a","port":1}',
                     b'{"service":"lintask","name":"a","port":0}',
                     b'{"service":"lintask","name":"a","port":true}',
                     b'{"service":"lintask","name":"a","port":"80"}',
                     b'{"service":"lintask","name":5,"port":80}'):
            self.assertIsNone(parse_answer(data, "10.0.0.1"), data)

    def test_control_characters_are_removed_from_the_name(self):
        data = b'{"service":"lintask","name":"pc\\u001b[31m\\n","port":80}'
        self.assertEqual(parse_answer(data, "10.0.0.1")["name"], "pc[31m")


class TestDiscoveryOverTheNetwork(unittest.TestCase):
    def setUp(self):
        self.port = _free_port()
        self.responder = DiscoveryResponder(self.port, tcp_port=9999, name="test-server")
        self.responder.start()
        self.addCleanup(self.responder.stop)

    def test_responder_answers_a_question(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(2)
            sock.sendto(request_packet(), ("127.0.0.1", self.port))
            data, _ = sock.recvfrom(4096)
        self.assertEqual(parse_answer(data, "127.0.0.1")["port"], 9999)

    def found(self, broadcasts=(), addresses=(), own=(), timeout=0.5):
        targets = discovery.SearchTargets(list(broadcasts), list(addresses), set(own))
        with mock.patch.object(discovery, "_search_targets", return_value=targets):
            return discover_servers(self.port, timeout=timeout)

    def test_servers_are_found(self):
        self.assertEqual(self.found(["127.0.0.1"]),
                         [{"name": "test-server", "host": "127.0.0.1", "port": 9999}])

    def test_own_servers_are_left_out(self):
        self.assertEqual(self.found(["127.0.0.1"], own=["127.0.0.1"]), [])

    def test_addresses_are_asked_when_no_broadcast_answers(self):
        # 192.0.2.0/24 is reserved for documentation: nothing answers there.
        servers = self.found(["192.0.2.255"], ["192.0.2.1", "127.0.0.1", "192.0.2.2"])
        self.assertEqual([server["host"] for server in servers], ["127.0.0.1"])

    def test_addresses_are_not_asked_after_a_broadcast_answered(self):
        with mock.patch.object(discovery, "_ask", wraps=discovery._ask) as ask:
            self.found(["127.0.0.1"], ["127.0.0.2"])
        self.assertEqual(ask.call_count, 1)

    def test_many_addresses_do_not_block_the_search(self):
        addresses = [f"192.0.2.{index}" for index in range(1, 255)] + ["127.0.0.1"]
        started = time.monotonic()
        servers = self.found([], addresses, timeout=1)
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual([server["host"] for server in servers], ["127.0.0.1"])

    def test_second_responder_on_the_same_port_fails(self):
        with self.assertRaises(OSError):
            DiscoveryResponder(self.port)


class TestSearchTargets(unittest.TestCase):
    @staticmethod
    def _address(ip, netmask, broadcast=None):
        return mock.Mock(family=socket.AF_INET, address=ip, netmask=netmask, broadcast=broadcast)

    def targets(self, interfaces, neighbors=(), default=("eth0",)):
        with mock.patch.object(discovery.psutil, "net_if_addrs", return_value=interfaces), \
                mock.patch.object(discovery, "_known_neighbors", return_value=list(neighbors)), \
                mock.patch.object(discovery, "_default_interfaces", return_value=set(default)):
            return discovery._search_targets()

    def test_home_network_is_asked_address_by_address(self):
        targets = self.targets({"eth0": [self._address("192.168.178.20", "255.255.255.0",
                                                       "192.168.178.255")]})
        self.assertEqual(targets.broadcasts, ["192.168.178.255", "255.255.255.255"])
        self.assertEqual(len(targets.addresses), 253)
        self.assertIn("192.168.178.1", targets.addresses)
        self.assertIn("192.168.178.254", targets.addresses)
        self.assertNotIn("192.168.178.20", targets.addresses)
        self.assertEqual(targets.own, {"192.168.178.20"})

    def test_known_neighbors_and_the_home_network_come_first(self):
        targets = self.targets(
            {"docker": [self._address("10.0.3.1", "255.255.255.0")],
             "eth0": [self._address("192.168.178.20", "255.255.255.0")]},
            neighbors=["192.168.178.188", "8.8.8.8"])
        self.assertEqual(targets.addresses[:2], ["192.168.178.188", "192.168.178.1"])
        self.assertNotIn("8.8.8.8", targets.addresses)
        self.assertEqual(targets.addresses.count("192.168.178.188"), 1)
        self.assertLess(targets.addresses.index("192.168.178.254"),
                        targets.addresses.index("10.0.3.2"))

    def test_big_or_public_networks_only_get_the_broadcast(self):
        targets = self.targets({"eth0": [self._address("10.1.2.3", "255.0.0.0"),
                                         self._address("8.8.4.4", "255.255.255.0")]})
        self.assertEqual(targets.broadcasts, ["10.255.255.255", "255.255.255.255", "8.8.4.255"])
        self.assertEqual(targets.addresses, [])

    def test_loopback_is_not_asked(self):
        targets = self.targets({"lo": [self._address("127.0.0.1", "255.0.0.0")]})
        self.assertEqual(targets, discovery.SearchTargets(["255.255.255.255"], [], {"127.0.0.1"}))


class TestShareServerProcess(unittest.TestCase):
    """The real server, started the way the window starts it."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_for(self, server, states, seconds=60):
        deadline = time.monotonic() + seconds
        while server.state not in states and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        return server.state

    def test_command_runs_this_program_as_managed_server(self):
        command = server_command(8765)
        self.assertTrue(os.path.isfile(command[command.index("--server") - 1]))
        self.assertEqual(command[-4:], ["--server", "--managed", "--port", "8765"])

    def test_start_answer_and_stop(self):
        port = _free_port()
        server = ShareServer()
        self.addCleanup(server.stop)
        server.start(port, "ABCDEFGHJKLMNPQR")
        self.assertEqual(self.wait_for(server, ("running", "failed")), "running", server.error)

        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.request("GET", "/api/v1/snapshot")
        self.assertEqual(connection.getresponse().status, 401)
        connection.close()

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(5)
            sock.sendto(request_packet(), ("127.0.0.1", port))
            data, _ = sock.recvfrom(4096)
        self.assertEqual(parse_answer(data, "127.0.0.1")["port"], port)

        server.stop()
        self.assertEqual(server.state, "stopped")
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2).close()

    def test_port_in_use_is_reported(self):
        port = _free_port()
        blocker = socket.socket()
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("0.0.0.0", port))
        blocker.listen()
        self.addCleanup(blocker.close)
        server = ShareServer()
        self.addCleanup(server.stop)
        server.start(port, "ABCDEFGHJKLMNPQR")
        self.assertEqual(self.wait_for(server, ("running", "failed")), "failed")
        self.assertIn(str(port), server.error)


class TestSettingsPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from pages.settings_page import SettingsPage
        self.settings = Settings()
        self.settings.share_code = "ABCDEFGHJKLMNPQR"
        self.page = SettingsPage(self.settings)
        self.addCleanup(self.page.deleteLater)

    def test_code_and_state_are_shown(self):
        self.page.show_share_state("running", "", "192.168.1.5", 8765)
        self.assertEqual(self.page.share_code_edit.text(), "ABCD-EFGH-JKLM-NPQR")
        self.assertIn("192.168.1.5", self.page.share_status.text())
        self.page.show_share_state("failed", "port busy", "", 8765)
        self.assertIn("port busy", self.page.share_status.text())

    def test_found_server_fills_in_the_connection(self):
        self.page._on_servers_found([{"name": "ketchuppc", "host": "192.168.1.5", "port": 8800}])
        self.assertEqual(self.page.remote_host_edit.text(), "192.168.1.5")
        self.assertEqual(self.page.remote_port_spin.value(), 8800)
        self.assertTrue(self.page.remote_enabled_check.isChecked())
        self.assertIn("ketchuppc", self.page.remote_search_status.text())
        self.assertFalse(self.page.remote_search_status.isHidden())

    def test_choice_between_several_servers(self):
        servers = [{"name": "a", "host": "10.0.0.1", "port": 8765},
                   {"name": "b", "host": "10.0.0.2", "port": 8765}]
        self.page._on_servers_found(servers)
        self.assertFalse(self.page.remote_found_combo.isHidden())
        self.page._use_found_server(1)
        self.assertEqual(self.page.remote_host_edit.text(), "10.0.0.2")

    def test_nothing_found(self):
        self.page._on_servers_found([])
        self.assertEqual(self.page.remote_host_edit.text(), self.settings.remote_host)
        self.assertTrue(self.page.remote_found_combo.isHidden())


class TestSavedServers(unittest.TestCase):
    """Several servers in the settings: saving, switching and removing them."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from pages.settings_page import SettingsPage
        self.settings = Settings()
        self.addCleanup(self._forget_servers)
        self._forget_servers()
        self.page = SettingsPage(self.settings)
        self.addCleanup(self.page.deleteLater)
        self.changes = []
        self.page.remoteConnectionChanged.connect(lambda *args: self.changes.append(args))

    def _forget_servers(self):
        self.settings.set_remote_servers([])
        self.settings.remote_host = "127.0.0.1"
        self.settings.remote_port = 8765
        self.settings.remote_token = ""
        self.settings.remote_enabled = False

    def connect_to(self, name, host, token, port=8765):
        page = self.page
        page.remote_enabled_check.setChecked(True)
        page.remote_name_edit.setText(name)
        page.remote_host_edit.setText(host)
        page.remote_port_spin.setValue(port)
        page.remote_token_edit.setText(token)
        page._apply_remote_connection()

    def test_list_is_empty_and_locked_at_first(self):
        self.assertEqual(self.page.remote_saved_combo.count(), 0)
        self.assertFalse(self.page.remote_saved_combo.isEnabled())
        self.assertFalse(self.page.remote_remove_button.isEnabled())

    def test_every_applied_server_is_saved(self):
        self.connect_to("PC", "10.0.0.1", "one")
        self.connect_to("Proxmox", "10.0.0.2", "two")
        combo = self.page.remote_saved_combo
        self.assertEqual([combo.itemText(i) for i in range(combo.count())],
                         ["PC (10.0.0.1)", "Proxmox (10.0.0.2)"])
        self.assertEqual(combo.currentIndex(), 1)
        self.assertTrue(self.page.remote_remove_button.isEnabled())
        self.assertEqual(self.changes[-1], (True, "10.0.0.2", 8765, "two"))

    def test_server_without_a_name_is_listed_by_its_address(self):
        self.connect_to("", "10.0.0.1", "one")
        self.assertEqual(self.page.remote_saved_combo.itemText(0), "10.0.0.1")

    def test_switching_off_does_not_save_a_server(self):
        self.page.remote_enabled_check.setChecked(False)
        self.page._apply_remote_connection()
        self.assertEqual(self.settings.remote_servers, [])
        self.assertEqual(self.changes, [(False, "127.0.0.1", 8765, "")])

    def test_choosing_a_saved_server_switches_to_it(self):
        self.connect_to("PC", "10.0.0.1", "one")
        self.connect_to("Proxmox", "10.0.0.2", "two", port=8800)
        self.page.remote_enabled_check.setChecked(False)
        self.page._apply_remote_connection()
        self.page._use_saved_server(0)
        self.assertEqual(self.changes[-1], (True, "10.0.0.1", 8765, "one"))
        self.assertEqual(self.page.remote_name_edit.text(), "PC")
        self.assertEqual(self.page.remote_token_edit.text(), "one")
        self.assertTrue(self.settings.remote_enabled)
        self.assertEqual(self.settings.remote_host, "10.0.0.1")
        self.assertEqual(self.page.remote_saved_combo.currentIndex(), 0)
        self.assertEqual(len(self.settings.remote_servers), 2)

    def test_saved_servers_are_there_after_a_restart(self):
        from pages.settings_page import SettingsPage
        self.connect_to("PC", "10.0.0.1", "one")
        self.connect_to("Proxmox", "10.0.0.2", "two")
        page = SettingsPage(Settings())
        self.addCleanup(page.deleteLater)
        self.assertEqual(page.remote_saved_combo.count(), 2)
        self.assertEqual(page.remote_saved_combo.currentText(), "Proxmox (10.0.0.2)")
        self.assertEqual(page.remote_name_edit.text(), "Proxmox")

    def test_removing_the_server_in_use_goes_back_to_this_pc(self):
        self.connect_to("PC", "10.0.0.1", "one")
        self.connect_to("Proxmox", "10.0.0.2", "two")
        self.page._remove_saved_server()
        self.assertEqual([s["name"] for s in self.settings.remote_servers], ["PC"])
        self.assertEqual(self.changes[-1], (False, "127.0.0.1", 8765, ""))
        self.assertFalse(self.settings.remote_enabled)
        self.assertEqual(self.settings.remote_token, "")
        self.assertFalse(self.page.remote_enabled_check.isChecked())
        self.assertEqual(self.page.remote_token_edit.text(), "")
        self.assertEqual(self.page.remote_saved_combo.currentIndex(), -1)
        self.assertFalse(self.page.remote_remove_button.isEnabled())

    def test_found_server_that_is_saved_brings_its_code(self):
        self.connect_to("Proxmox", "10.0.0.2", "two")
        self.connect_to("PC", "10.0.0.1", "one")
        self.page._on_servers_found([{"name": "pve", "host": "10.0.0.2", "port": 8765}])
        self.assertEqual(self.page.remote_name_edit.text(), "Proxmox")
        self.assertEqual(self.page.remote_token_edit.text(), "two")
        self.page._on_servers_found([{"name": "new", "host": "10.0.0.7", "port": 8765}])
        self.assertEqual(self.page.remote_name_edit.text(), "new")
        self.assertEqual(self.page.remote_token_edit.text(), "")


if __name__ == "__main__":
    unittest.main()

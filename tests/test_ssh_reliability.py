"""Проверки SSH на локальных двойниках, без сетевых обращений."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import paramiko

from app.errors import SSHExecutionError
from app.ssh_client import (
    SSHExecutor,
    log_command,
    service_restart_command,
    service_status_command,
)


class SSHConnectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.key = Path(directory.name) / "key"
        self.key.touch()
        self.known = Path(directory.name) / "hosts"
        self.executor = SSHExecutor(
            {
                "host": "lane.example",
                "key_path": str(self.key),
                "known_hosts": str(self.known),
            }
        )

    @patch("app.ssh_client.paramiko.SSHClient")
    def test_strict_verification_is_default(self, factory):
        self.known.touch()
        client = self.executor._connect()
        client.load_host_keys.assert_called_once_with(str(self.known))
        self.assertIsInstance(client.set_missing_host_key_policy.call_args.args[0], paramiko.RejectPolicy)
        self.assertFalse(client.connect.call_args.kwargs["allow_agent"])
        self.assertFalse(client.connect.call_args.kwargs["look_for_keys"])

    @patch("app.ssh_client.paramiko.SSHClient")
    def test_absent_trust_file_stops_before_connect(self, factory):
        with self.assertRaisesRegex(SSHExecutionError, "доверенных"):
            self.executor._connect()
        factory.return_value.connect.assert_not_called()
        factory.return_value.close.assert_called_once()

    @patch("app.ssh_client.paramiko.SSHClient")
    def test_malformed_hosts_are_handled_as_connection_failure(self, factory):
        self.known.touch()
        factory.return_value.load_host_keys.side_effect = ValueError("invalid host file")
        with self.assertRaisesRegex(SSHExecutionError, "invalid host file"):
            self.executor._connect()
        factory.return_value.connect.assert_not_called()
        factory.return_value.close.assert_called_once()

    def test_invalid_units_never_reach_shell(self):
        for unit in ("--all", "a.service extra", "*.service", "nginx\n", ""):
            with self.subTest(unit=unit):
                with self.assertRaises(SSHExecutionError):
                    service_restart_command(unit)
                with self.assertRaises(SSHExecutionError):
                    service_status_command(unit)
                with self.assertRaises(SSHExecutionError):
                    log_command({"source": "journal", "service": unit})
        self.assertIn("gate@front.service", service_restart_command("gate@front.service"))


class SSHChannelTests(unittest.TestCase):
    def setUp(self):
        self.channel = Mock()
        self.client = Mock()
        self.client.get_transport.return_value.open_session.return_value = self.channel
        self.executor = SSHExecutor({"command_timeout": 1})
        self.executor._connect = Mock(return_value=self.client)
        self.channel.recv_ready.return_value = False
        self.channel.recv_stderr_ready.return_value = False
        self.channel.exit_status_ready.return_value = True
        self.channel.recv_exit_status.return_value = 0

    def tearDown(self):
        self.client.close.assert_called_once()
        self.channel.close.assert_called()

    def test_unsignaled_close_is_not_success(self):
        self.channel.recv_exit_status.return_value = -1
        with (
            self.assertLogs("lane-ssh", level="ERROR"),
            self.assertRaisesRegex(SSHExecutionError, "без кода"),
        ):
            self.executor.run("status")

    def test_combined_output_limit(self):
        self.channel.recv_ready.return_value = True
        self.channel.recv.return_value = b"x" * 800
        self.channel.recv_stderr_ready.return_value = True
        self.channel.recv_stderr.return_value = b"y" * 300
        with (
            self.assertLogs("lane-ssh", level="ERROR"),
            self.assertRaisesRegex(SSHExecutionError, "1024"),
        ):
            self.executor.run("logs", max_output_bytes=1024)
        self.channel.recv.assert_called_once()
        self.channel.recv_stderr.assert_called_once()

    def test_multibyte_character_split_across_reads(self):
        chunks = [b"\xd0", b"\x90"]
        self.channel.recv_ready.side_effect = lambda: bool(chunks)
        self.channel.recv.side_effect = lambda count: chunks.pop(0)
        self.assertEqual(self.executor.run("logs").stdout, "А")

    def test_exec_acknowledgement_has_deadline(self):
        closed = threading.Event()
        self.channel.close.side_effect = closed.set

        def wait_for_close(_command):
            if not closed.wait(timeout=3):
                raise AssertionError("Таймер не закрыл SSH-канал.")
            raise paramiko.SSHException("closed")

        self.channel.exec_command.side_effect = wait_for_close
        with (
            self.assertLogs("lane-ssh", level="ERROR"),
            self.assertRaisesRegex(SSHExecutionError, "не завершилась"),
        ):
            self.executor.run("status")

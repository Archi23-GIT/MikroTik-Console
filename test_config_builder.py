import argparse
import asyncio
import contextlib
import importlib.util
import io
import ipaddress
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import mikrotik_language


spec = importlib.util.spec_from_file_location(
    "builder", Path(__file__).with_name("mikrotik-config-builder.py")
)
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class BuilderTests(unittest.TestCase):
    def test_ipv4_api_reads_own_ipv6_addresses(self):
        args = argparse.Namespace(port=8728, timeout=1, username="admin")
        writer = MagicMock()
        writer.wait_closed = AsyncMock()
        replies = [
            [("!done", {})],
            [("!re", {"name": "Glowny"}), ("!done", {})],
            [("!done", {})],
            [("!re", {"address": "fe80::1/64"}),
             ("!re", {"address": "fe80::2/64", "disabled": "true"}), ("!done", {})],
        ]
        with patch.object(builder.asyncio, "open_connection", AsyncMock(return_value=(object(), writer))), \
                patch.object(builder, "write_sentence", AsyncMock()) as write, \
                patch.object(builder, "read_command_reply", AsyncMock(side_effect=replies)):
            async def discover():
                return await builder.discover_one(
                    "192.168.99.1", args, "test", asyncio.Semaphore(1), None,
                    read_neighbors=True, local_interface="12",
                )

            result = asyncio.run(discover())
        self.assertEqual(result[3], {"fe80::1%12": "Glowny"})
        self.assertEqual(write.call_args.args[1], ["/ipv6/address/print"])

    def test_windows_bootstrap_respects_prefix_scope_and_limit(self):
        with patch.object(builder, "_windows_ipv4_networks", return_value=[
                ("12", "192.168.99.183", "192.168.99.0/24")]):
            hosts = builder.windows_ipv4_bootstrap_hosts(4096)
            self.assertEqual(len(hosts), 253)
            self.assertEqual(hosts["192.168.99.1"], "12")
            self.assertNotIn("192.168.99.183", hosts)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(builder.windows_ipv4_bootstrap_hosts(20), {})

    def test_windows_no_mndp_uses_ipv4_then_saves_only_verified_ipv6(self):
        async def discover(address, *args, **kwargs):
            if address == "192.168.99.1":
                self.assertEqual(kwargs["local_interface"], "12")
                return address, "Glowny", "", {"fe80::1%12": "Glowny"}
            return address, "Glowny", "", {}

        with tempfile.TemporaryDirectory() as directory:
            args = argparse.Namespace(ipv6=True, network=None, output=Path(directory)/"devices.json",
                                      force=True, username="admin", ssl=False, insecure=False,
                                      workers=4, max_hosts=20, port=8728, timeout=1)
            with patch.object(builder.sys, "platform", "win32"), \
                    patch.object(builder, "discover_ipv6_neighbors", return_value={}), \
                    patch.object(builder, "windows_ipv4_bootstrap_hosts", return_value={"192.168.99.1": "12"}), \
                    patch.object(builder, "discover_one", discover), \
                    patch.object(builder.getpass, "getpass", return_value="test"), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(asyncio.run(builder.run(args)), 0)
            self.assertEqual(json.loads(args.output.read_text())["devices"],
                             [{"name": "Glowny", "host": "fe80::1%12"}])

    def test_macos_ipv4_bootstrap_respects_prefix_scope_and_limit(self):
        with patch.object(builder, "_macos_ipv4_networks", return_value=[
                ("en0", "192.168.99.66", ipaddress.IPv4Network("192.168.99.0/24"))]):
            hosts = builder.macos_ipv4_bootstrap_hosts(4096)
            self.assertEqual(len(hosts), 253)
            self.assertEqual(hosts["192.168.99.1"], "en0")
            self.assertNotIn("192.168.99.66", hosts)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(builder.macos_ipv4_bootstrap_hosts(20), {})

    def test_macos_no_mndp_uses_ipv4_then_saves_only_verified_ipv6(self):
        async def discover(address, *args, **kwargs):
            if address == "192.168.99.1":
                self.assertEqual(kwargs["local_interface"], "en0")
                return address, "Glowny", "", {"fe80::1%en0": "Glowny"}
            if address == "fe80::1%en0":
                return address, "Glowny", "", {}
            return address, "", "timeout", {}

        with tempfile.TemporaryDirectory() as directory:
            args = argparse.Namespace(ipv6=True, network=None, output=Path(directory)/"devices.json",
                                      force=True, username="admin", ssl=False, insecure=False,
                                      workers=4, max_hosts=20, port=8728, timeout=1)
            with patch.object(builder.sys, "platform", "darwin"), \
                    patch.object(builder, "discover_ipv6_neighbors", return_value={}), \
                    patch.object(builder, "macos_ipv4_bootstrap_hosts", return_value={"192.168.99.1": "en0"}), \
                    patch.object(builder, "discover_one", discover), \
                    patch.object(builder.getpass, "getpass", return_value="test"), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(asyncio.run(builder.run(args)), 0)
            self.assertEqual(json.loads(args.output.read_text())["devices"],
                             [{"name": "Glowny", "host": "fe80::1%en0"}])

    def test_windows_broadcast_interfaces_and_numeric_scope(self):
        result = SimpleNamespace(returncode=0, stdout=json.dumps([
            {"Address": "192.168.99.10", "Prefix": 24, "Scope": 12},
            {"Address": "127.0.0.1", "Prefix": 8, "Scope": 1},
        ]))
        with patch.object(builder.sys, "platform", "win32"), \
                patch.object(builder.subprocess, "run", return_value=result) as run:
            self.assertEqual(builder._local_ipv4_broadcast_interfaces(),
                             [("12", "192.168.99.10", "192.168.99.255")])
            self.assertEqual(run.call_args.args[0][0], "powershell.exe")

    def test_macos_hex_netmask(self):
        result = SimpleNamespace(returncode=0, stdout=(
            "en7: flags=123\n\tinet 192.168.99.10 netmask 0xffffff00 broadcast 192.168.99.255\n"
        ))
        with patch.object(builder.sys, "platform", "darwin"), \
                patch.object(builder.subprocess, "run", return_value=result):
            self.assertEqual(builder._local_ipv4_broadcast_interfaces(),
                             [("en7", "192.168.99.10", "192.168.99.255")])

    def scan(self, *, ipv6, network, replies, discovered=None, language="pl"):
        with tempfile.TemporaryDirectory() as directory:
            args = argparse.Namespace(
                ipv6=ipv6, network=network, output=Path(directory) / "devices.json",
                force=True, username="admin", ssl=False, insecure=False,
                workers=4, max_hosts=20, port=8728, timeout=1,
            )
            args.output.write_text('{"previous": true}')
            output = io.StringIO()

            async def discover_one(address, *unused, **kwargs):
                identity = replies.get(address, "")
                return address, identity, "" if identity else "timeout", {}

            def discover_neighbors():
                self.assertIn("Przygotowanie" if language == "pl" else "Preparing", output.getvalue())
                return discovered or {}

            with patch.object(mikrotik_language, "LANGUAGE", language), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
                    patch.object(builder.getpass, "getpass", return_value="test"), \
                    patch.object(builder, "discover_one", discover_one), \
                    patch.object(builder, "discover_ipv6_neighbors", discover_neighbors):
                code = asyncio.run(builder.run(args))
            return code, json.loads(args.output.read_text()), output.getvalue()

    def test_ipv4_results_and_duplicate_identity(self):
        code, config, output = self.scan(
            ipv6=False, network="10.0.138.0/29",
            replies={"10.0.138.2": "S02-R1", "10.0.138.3": "S02-R1",
                     "10.0.138.4": "S03-R1"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(config["devices"], [
            {"name": "S02-R1", "host": "10.0.138.2"},
            {"name": "S03-R1", "host": "10.0.138.4"},
        ])
        self.assertIn("Pominięto 1", output)
        self.assertIn("3 z 6", output)
        self.assertNotIn("timeout", output)
        self.assertNotIn("[10.0.138.", output)

    def test_automatic_ipv6_excludes_ipv4_bootstrap(self):
        code, config, _ = self.scan(
            ipv6=True, network=None,
            discovered={"10.0.138.2": "en7", "fe80::2%en7": "en7",
                        "fe80::3%en7": "en7"},
            replies={"10.0.138.2": "S02-R1", "fe80::2%en7": "S02-R1",
                     "fe80::3%en7": "S02-R1"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(config["devices"], [{"name": "S02-R1", "host": "fe80::2%en7"}])

    def test_explicit_ipv6_network(self):
        code, config, output = self.scan(
            ipv6=True, network="fd00::/126", replies={"fd00::2": "S02-R1"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(config["devices"], [{"name": "S02-R1", "host": "fd00::2"}])
        self.assertIn("[fd00::1] timeout", output)

    def test_no_results_preserves_existing_config(self):
        code, config, output = self.scan(ipv6=False, network="10.0.138.0/30", replies={})
        self.assertEqual(code, 1)
        self.assertEqual(config, {"previous": True})
        self.assertNotIn("timeout", output)
        self.assertNotIn("[10.0.138.", output)

    def test_english_scan_keeps_same_configuration(self):
        code, config, output = self.scan(
            ipv6=False, network="10.0.138.0/30",
            replies={"10.0.138.1": "S01-R1"}, language="en",
        )
        self.assertEqual(code, 0)
        self.assertEqual(config["devices"], [{"name": "S01-R1", "host": "10.0.138.1"}])
        self.assertIn("Scanning 10.0.138.0/30", output)
        self.assertIn("Saved 1 devices", output)
        self.assertNotIn("Skanuję", output)
        self.assertIn("1 of 2 addresses checked", output)
        self.assertNotIn("timeout", output)


if __name__ == "__main__":
    unittest.main()

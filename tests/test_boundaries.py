import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from app import Panel
from backups import Backups, valid_backup_id, valid_world_name
from cloud_access import CloudAccess, write_private_json
from config import load_config, host_port
from instances import neoforge_mc, safe_extract, update_properties
from minecraft import Minecraft, PanelError
from monitor import LogWatcher, Rcon, match_log_line
from platform_ops import GameService, LinuxMetrics, clone
from security import read_private_json


class InDirectory(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()

    def panel_config(self):
        config_file = self.base / "test.json"
        config_file.write_text(json.dumps({"state_dir": "./state", "server_root": "./data", "service_manager": "none"}))
        return load_config(config_file, environ={})


class ConfigTests(InDirectory):
    def test_defaults_without_external_services(self):
        config = self.panel_config()
        self.assertEqual(config["listen_address"], "127.0.0.1")
        self.assertEqual(config["listen_port"], 18080)
        self.assertEqual((config["game_port"], config["rcon_port"]), (25565, 25575))
        self.assertEqual(config["default_instance_path"], self.base / "data/server")
        self.assertEqual(config["instances_dir"], self.base / "data/instances")
        self.assertFalse(config["cloud_enabled"])
        self.assertFalse(config["tailscale_enabled"])
        self.assertIsNone(config["frp_log_dir"])

    def test_file_environment_cli_precedence(self):
        path = self.base / "config.json"
        path.write_text('{"listen_port":19001,"server_root":"./data"}')
        settings = load_config(None, {"listen_port": 19003}, {
            "BLOCKPILOT_CONFIG": str(path), "BLOCKPILOT_LISTEN_PORT": "19002", "BLOCKPILOT_TAILSCALE_ENABLED": "true"})
        self.assertEqual(settings["listen_port"], 19003)
        self.assertTrue(settings["tailscale_enabled"])

    def test_reject_invalid_config(self):
        path = self.base / "config.json"
        for document in ('[]', '{"unknown":true}', '{"listen_port":true}',
                         '{"listen_address":"0.0.0.0"}', '{"service_name":"--help"}',
                         '{"server_root":"./data","state_dir":"./data/server/state"}'):
            with self.subTest(document=document):
                path.write_text(document)
                with self.assertRaises(ValueError):
                    load_config(path, environ={})

    def test_public_address(self):
        self.assertEqual(host_port("[2001:db8::4]:25565"), ("2001:db8::4", 25565))
        for address in ("https://example.com", "example.com", "example.com:65536", "name@example.com:1234"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                host_port(address)


class MinecraftTests(InDirectory):
    def setUp(self):
        super().setUp()
        config = self.panel_config()
        self.root, self.state = config["default_instance_path"], config["state_dir"]
        self.root.mkdir(parents=True)
        self.state.mkdir(mode=0o700)
        self.mc = Minecraft(self.root, self.state, config)

    def test_files_reject_traversal_links_and_special_files(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret").write_text("private")
        (self.root / "link").symlink_to(outside)
        (self.root / "direct").symlink_to(outside / "secret")
        os.mkfifo(self.root / "pipe")
        for name in ("../outside/secret", "x/../secret", "/etc/passwd", "link/secret", "direct"):
            with self.subTest(name=name):
                with self.assertRaises(PanelError):
                    self.mc.path(name)
                with self.assertRaises(PanelError):
                    with self.mc.open_binary(name):
                        pass
        with self.assertRaises(PanelError):
            with self.mc.open_binary("pipe"):
                pass
        with self.assertRaises(PanelError):
            self.mc.upload("link/secret", io.BytesIO(b"new"), 3, True, "test")
        self.assertEqual((outside / "secret").read_text(), "private")

    def test_upload_is_atomic_and_validates_length(self):
        self.mc.upload("file.txt", io.BytesIO(b"safe"), 4, False, "test")
        with self.assertRaises(PanelError):
            self.mc.upload("file.txt", io.BytesIO(b"new"), 3, False, "test")
        with self.assertRaises(PanelError):
            self.mc.upload("file.txt", io.BytesIO(b"new"), 4, True, "test")
        self.assertEqual((self.root / "file.txt").read_bytes(), b"safe")
        self.assertEqual(list(self.root.glob(".blockpilot-*")), [])

    def test_upload_free_space_reserve(self):
        self.mc.config["disk_reserve_bytes"] = 1 << 61
        with self.assertRaises(PanelError) as error:
            self.mc.upload("file.txt", io.BytesIO(b"test"), 4, False, "test")
        self.assertEqual(error.exception.status, 507)

    def test_config_edit_keeps_redacted_value(self):
        properties = self.root / "server.properties"
        properties.write_text("rcon.password=some-test-value\nlevel-name=world\n")
        displayed = self.mc.read_file("server.properties")["text"]
        self.assertNotIn("some-test-value", displayed)
        self.mc.write_config("server.properties", displayed.replace("=world", "=new-world"), "test")
        self.assertIn("rcon.password=some-test-value", properties.read_text())
        self.assertEqual(properties.stat().st_mode & 0o777, 0o600)

    def test_config_redacts_full_java_properties_continuations(self):
        properties = self.root / "server.properties"
        secret = "rcon\\.password : first-part\\\n    second-part\n"
        properties.write_text(secret + "level-name=world\n")
        displayed = self.mc.read_file("server.properties")["text"]
        self.assertNotIn("first-part", displayed)
        self.assertNotIn("second-part", displayed)
        self.mc.write_config("server.properties", displayed, "test")
        self.assertEqual(properties.read_text(), secret + "level-name=world\n")

    def test_config_replaces_duplicate_properties(self):
        properties = self.root / "server.properties"
        properties.write_text("server-ip=bad\nserver-ip:0.0.0.0\nserver\\-ip 0.0.0.0\n")
        update_properties(properties, {"server-ip": "127.0.0.1"})
        self.assertEqual(properties.read_text().splitlines(), ["server-ip=127.0.0.1"])

    def test_command_cleaning(self):
        self.assertEqual(Minecraft.clean_command('  /say "Hello"  '), 'say "Hello"')
        for command in ("", "/", "/   ", "list\nstop", "list\r", "\nlist", "say \0", "say \u2028", [], "x" * 3001):
            with self.subTest(command=command), self.assertRaises(PanelError):
                Minecraft.clean_command(command)
        with patch.object(Rcon, "connect") as connect, self.assertRaises(PanelError):
            Rcon(25575, "test").command("list\nstop")
        connect.assert_not_called()


class BackupTests(InDirectory):
    def test_ids_and_world_names(self):
        self.assertTrue(valid_backup_id("20240102-123456"))
        self.assertTrue(valid_backup_id("20240102-123456-ab12"))
        for value in ("../20240102-123456", "20240102-123456/../x", "20240102-123456\n", [], None):
            self.assertFalse(valid_backup_id(value))
        for value in ("../world", ".", "region/world", "region\\world", 1):
            self.assertFalse(valid_world_name(value))

    def test_save_on_runs_after_failed_flush(self):
        root = self.base / "game"
        (root / "world").mkdir(parents=True)
        manager = Backups.__new__(Backups)
        manager.root = self.base / "backups"
        manager.root.mkdir()
        manager.mc = Mock(metrics={"ready": True})
        manager.log_offset = Mock(return_value=(0, 0, 0))
        manager.mc.send_console.side_effect = [None, PanelError("FIFO failure"), None]
        manager.instances = Mock(registry={"active": "game"})
        entry = {"id": "game", "path": str(root)}
        with patch("backups.shutil.disk_usage", return_value=Mock(free=4 * 2 ** 30)):
            with self.assertRaises(PanelError):
                manager.snapshot(entry, "test", "", {})
        self.assertEqual([call.args[0] for call in manager.mc.send_console.call_args_list],
                         ["save-off", "save-all flush", "save-on"])


    def test_restore_prepares_all_worlds_before_replacement(self):
        root, backup = self.base / "game", self.base / "backup"
        for directory in (root / "world", root / "world_nether", backup / "world", backup / "world_nether"):
            directory.mkdir(parents=True)
            (directory / "region").write_text(str(directory))
        manager = Backups.__new__(Backups)
        with patch("backups.clone", side_effect=[None, OSError("copy failure")]):
            with self.assertRaises(OSError):
                manager.restore_worlds(backup, root, ["world", "world_nether"], {})
        self.assertEqual((root / "world/region").read_text(), str(root / "world"))
        self.assertEqual((root / "world_nether/region").read_text(), str(root / "world_nether"))
        self.assertEqual(list(root.glob(".restore-*")), [])


class ArchiveTests(InDirectory):
    def make_archive(self, entries):
        archive = self.base / "sample.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for name, kind, link in entries:
                member = tarfile.TarInfo(name)
                member.type, member.linkname = kind, link
                if member.isfile():
                    member.size = 4
                    member.mode = 0o4755
                    tar.addfile(member, io.BytesIO(b"java"))
                else:
                    tar.addfile(member)
        return archive

    def test_reject_archive_escapes(self):
        root = self.base / "out"
        root.mkdir()
        cases = [[("../escape", tarfile.REGTYPE, "")], [("/absolute", tarfile.REGTYPE, "")],
                 [("release/bin", tarfile.SYMTYPE, "../../outside")],
                 [("release/out", tarfile.LNKTYPE, "../outside")],
                 [("release/bin", tarfile.SYMTYPE, "real"), ("release/real", tarfile.DIRTYPE, ""),
                  ("release/bin/injected", tarfile.REGTYPE, "")]]
        for entries in cases:
            with self.subTest(entries=entries), self.assertRaises(PanelError):
                safe_extract(self.make_archive(entries), root)
            self.assertEqual(list(root.iterdir()), [])

    def test_safe_archive_keeps_internal_links_and_removes_setuid(self):
        root = self.base / "out"
        root.mkdir()
        entries = [("release/bin/java", tarfile.REGTYPE, ""),
                   ("release/bin/java-link", tarfile.SYMTYPE, "java"),
                   ("release/bin/hard", tarfile.LNKTYPE, "release/bin/java")]
        safe_extract(self.make_archive(entries), root)
        self.assertEqual((root / "release/bin/java-link").read_bytes(), b"java")
        self.assertEqual((root / "release/bin/hard").stat().st_ino, (root / "release/bin/java").stat().st_ino)
        self.assertEqual((root / "release/bin/java").stat().st_mode & 0o7777, 0o700)


class ParsingTests(InDirectory):
    def test_neoforge_to_minecraft(self):
        self.assertEqual(neoforge_mc("21.1.42"), "1.21.1")
        self.assertEqual(neoforge_mc("21.0.15-beta"), "1.21")
        self.assertEqual(neoforge_mc("20.4.237"), "1.20.4")
        self.assertIsNone(neoforge_mc("invalid"))

    def test_multiline_neoforge_record(self):
        receiver = Mock()
        watcher = LogWatcher(receiver, self.base / "logs/latest.log")
        receiver.logs = watcher
        watcher.line("[02Jan2024 12:34:56.789] [Server thread/INFO] [minecraft/DedicatedServer]: Done (1.234s)! For help", False)
        watcher.line("second line", False)
        watcher.finish()
        record, replay = receiver.on_record.call_args.args
        self.assertEqual((record["thread"], record["level"], replay), ("Server thread", "INFO", False))
        self.assertTrue(record["text"].endswith("\nsecond line"))


    def test_paper_log_without_thread_name(self):
        record = match_log_line("[12:34:56 INFO]: Unexpected output")
        self.assertIsNone(record)
        record = match_log_line("[12:34:56] [INFO]: Test")
        self.assertEqual(record[1:], ("", "INFO", "", "Test"))
        record = match_log_line("[12:34:56] [Server thread/INFO]: Test")
        self.assertEqual(record[1:], ("Server thread", "INFO", "", "Test"))


class PlatformTests(InDirectory):
    def test_linux_cpu_memory_and_process_stat(self):
        (self.base / "stat").write_text("cpu 5 1 2 10 3 4 5 6 7 8\n")
        (self.base / "meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 333 kB\nSwapTotal: 200 kB\nSwapFree: 180 kB\n")
        (self.base / "pressure").mkdir()
        (self.base / "pressure/memory").write_text("some avg10=22.00\nfull avg10=2.00 avg60=1.00\n")
        thread = self.base / "41/task/42"
        thread.mkdir(parents=True)
        fields = ["S", *map(str, range(1, 22))]
        (self.base / "41/stat").write_text("41 (java with ) parens) " + " ".join(fields))
        (thread / "stat").write_text("42 (Server thread) " + " ".join(fields))
        proc = LinuxMetrics(self.base)
        self.assertEqual(proc.host_cpu(), (5, 2, 13, 16))
        self.assertEqual(proc.host_memory(), {"memory": 1024000, "memFree": 33, "pressure": 2,
                                            "swapUsed": 20480, "swapTotal": 204800})
        self.assertEqual(proc.task(41)["rss"], 21 * proc.page_bytes)
        self.assertEqual(proc.task(41)["pageins"], 9)
        self.assertEqual(proc.threads(41)[42], ("Server thread", 23 * proc.tick_ns))

    def test_systemd_user_and_system_commands(self):
        for scope, sudo in (("user", False), ("system", True)):
            settings = self.panel_config() | {"service_manager": "systemd", "service_name": "test.service",
                                               "service_scope": scope, "service_sudo": sudo}
            with self.subTest(scope=scope), patch("platform_ops.sys.platform", "linux"):
                service = GameService(settings)
                prefix = ["/usr/bin/systemctl"] + (["--user"] if scope == "user" else [])
                with patch("platform_ops.subprocess.run", return_value=subprocess.CompletedProcess(
                        [], 0, stdout="MainPID=345\n")) as run:
                    self.assertEqual(service.pid(), 345)
                    self.assertEqual(run.call_args.args[0], prefix + ["show", "-p", "MainPID", "--", "test.service"])
                with patch("platform_ops.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run:
                    self.assertTrue(service.run("restart"))
                    command = prefix + ["restart", "test.service"]
                    self.assertEqual(run.call_args.args[0], ["/usr/bin/sudo", "-n", *command] if sudo else command)


    def test_linux_copy_falls_back_after_partial_reflink(self):
        source = self.base / "source"
        target = self.base / "target"
        source.mkdir()
        (source / "region").write_text("world")
        def fail_copy(command, **options):
            target.mkdir()
            (target / "partial").write_text("incomplete")
            raise subprocess.CalledProcessError(1, command)
        with patch("platform_ops.sys.platform", "linux"), patch("platform_ops.subprocess.run", side_effect=fail_copy) as run:
            clone(source, target)
        self.assertIn("--reflink=auto", run.call_args.args[0])
        self.assertEqual((target / "region").read_text(), "world")
        self.assertFalse((target / "partial").exists())


class CredentialTests(InDirectory):
    def test_private_files_and_cloud_session(self):
        path = self.base / "cloud-gateway.json"
        write_private_json(path, {"origin": "https://panel.example.org", "proof": "a" * 43})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        cloud = CloudAccess(self.base)
        with self.assertRaises(PanelError):
            cloud.set_password("tooshort")
        cloud.set_password("a sensible test password")
        self.assertEqual((self.base / "cloud-password.json").stat().st_mode & 0o777, 0o600)
        cookie = cloud.login("192.0.2.4", "a sensible test password")
        headers = {"Cookie": cookie.split(";", 1)[0]}
        self.assertTrue(cloud.signed_in(headers))
        cloud.set_password("new sensible test password")
        self.assertFalse(cloud.signed_in(headers))
        path.chmod(0o644)
        with self.assertRaises(PermissionError):
            read_private_json(path)


class HTTPTests(InDirectory):
    def setUp(self):
        super().setUp()
        config = self.panel_config()
        self.mc = Mock(config=config)
        self.mc.upload.return_value = {"uploaded": "a.txt", "size": 1}
        self.panel = Panel("127.0.0.1", 0, self.mc, Mock(), "", "")
        self.thread = threading.Thread(target=self.panel.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_panel)

    def stop_panel(self):
        self.panel.shutdown()
        self.panel.server_close()
        self.thread.join(timeout=2)

    def request(self, method, path, payload, headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.panel.server_port, timeout=2)
        try:
            connection.request(method, path, payload, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_origin_applies_to_binary_upload(self):
        path = "/api/files/upload?path=a.txt"
        code, _ = self.request("POST", path, b"a", {"Origin": "https://example.org"})
        self.assertEqual(code, 403)
        self.mc.upload.assert_not_called()
        expected = f"http://127.0.0.1:{self.panel.server_port}"
        code, result = self.request("POST", path, b"a", {"Origin": expected})
        self.assertEqual((code, result["size"]), (200, 1))

    def test_rebinding_and_malformed_json(self):
        code, _ = self.request("GET", "/api/access", None, {"Host": "example.org"})
        self.assertEqual(code, 403)
        expected = f"http://127.0.0.1:{self.panel.server_port}"
        headers = {"Origin": expected, "Content-Type": "application/json"}
        for body in (b"[]", b'{"x":NaN}', b'{"x":"\\ud800"}'):
            code, _ = self.request("POST", "/api/console", body, headers)
            self.assertEqual(code, 400)
        self.mc.submit_console.assert_not_called()

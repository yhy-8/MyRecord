"""客户端本地助手测试：SSH 双模式配置、设备身份、毫秒时间戳 id、打包路径与入口。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from client import __main__ as client_main
from client import config as client_config
from client import identity
from client import sync as client_sync


class ClientEntryIdTests(unittest.TestCase):
    """条目标识 = 写入毫秒时间戳：时间戳即 id，去重 / 删除直接按时间戳比对。"""

    def test_entry_id_is_the_ts_string(self):
        i1 = identity.make_entry_id(1717200000123)
        self.assertEqual(i1, "1717200000123")
        self.assertEqual(i1, identity.make_entry_id(1717200000123))
        self.assertNotEqual(i1, identity.make_entry_id(1717200000124))
        self.assertEqual(identity.make_entry_id(1717200000124), "1717200000124")

    def test_device_name_defaults_to_hostname(self):
        with patch.object(
            client_config, "load", return_value={"client": {"device_name": ""}}
        ), patch.object(identity, "_hostname", return_value="myhost"):
            self.assertEqual("myhost", identity.device_name())

    def test_device_name_prefers_custom_config_name(self):
        with patch.object(
            client_config, "load", return_value={"client": {"device_name": "MyLaptop"}}
        ), patch.object(identity, "_hostname", return_value="myhost"):
            self.assertEqual("MyLaptop", identity.device_name())

    def test_no_credentials_helpers_remain(self):
        self.assertFalse(hasattr(identity, "credentials_path"))
        self.assertFalse(hasattr(identity, "load"))
        self.assertFalse(hasattr(identity, "save"))
        self.assertFalse(hasattr(identity, "require"))


class ClientConfigTests(unittest.TestCase):
    def test_default_ssh_mode_is_config(self):
        missing = Path(tempfile.mkdtemp(prefix="cfg-")) / "config.yaml"
        with patch.object(client_config, "config_path", return_value=missing):
            value = client_config.load()
        ssh = value["client"]["ssh"]
        self.assertEqual("config", ssh["mode"])
        self.assertEqual("", ssh["remote_dir"])
        self.assertEqual("", ssh["config"]["host"])
        self.assertEqual(22, ssh["direct"]["port"])
        self.assertNotIn("server_url", value["client"])
        self.assertNotIn("verify", value["client"])

    def test_direct_mode_resolves_relative_identity_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "config.yaml"
            cfg_file.write_text(
                "client:\n"
                "  ssh:\n"
                "    mode: direct\n"
                "    remote_dir: /opt/myrecord_srv\n"
                "    direct:\n"
                "      host: 1.2.3.4\n"
                "      port: 2222\n"
                "      user: root\n"
                "      identity: ./id_ed25519\n",
                encoding="utf-8",
            )
            with patch.object(client_config, "config_path", return_value=cfg_file):
                loaded = client_config.load()
            ssh = loaded["client"]["ssh"]
            self.assertEqual("direct", ssh["mode"])
            self.assertEqual("/opt/myrecord_srv", ssh["remote_dir"])
            self.assertEqual("1.2.3.4", ssh["direct"]["host"])
            self.assertEqual(2222, ssh["direct"]["port"])
            self.assertEqual("root", ssh["direct"]["user"])
            self.assertEqual(str((root / "id_ed25519").resolve()), ssh["direct"]["identity"])

    def test_set_device_name_preserves_ssh_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.yaml"
            cfg_file.write_text(
                "client:\n"
                "  ssh:\n"
                "    mode: config\n"
                "    config:\n"
                "      host: mybox\n"
                '  device_name: ""  # comment\n',
                encoding="utf-8",
            )
            with patch.object(client_config, "config_path", return_value=cfg_file):
                client_config.set_device_name("Desk01")
                loaded = client_config.load()
            self.assertEqual("Desk01", loaded["client"]["device_name"])
            self.assertEqual("mybox", loaded["client"]["ssh"]["config"]["host"])
            self.assertIn("# comment", cfg_file.read_text(encoding="utf-8"))

    def test_set_device_name_handles_four_space_indent(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.yaml"
            cfg_file.write_text(
                "client:\n"
                "    ssh:\n"
                "        mode: config\n"
                "        remote_dir: /srv/server\n"
                "        config:\n"
                "            host: mybox\n"
                '    device_name: ""\n',
                encoding="utf-8",
            )
            with patch.object(client_config, "config_path", return_value=cfg_file):
                client_config.set_device_name("Box4")
                loaded = client_config.load()
            self.assertEqual("Box4", loaded["client"]["device_name"])
            self.assertEqual("mybox", loaded["client"]["ssh"]["config"]["host"])

    def test_file_lock_serializes_threads_even_without_fcntl(self):
        """模拟 Windows（fcntl=None）：同进程多线程仍受进程内锁保护，不会并发交错。"""
        import threading
        import time
        from client import file_lock as client_file_lock

        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / ".journal.lock"
            events: list[str] = []
            entered = threading.Event()

            def worker_a():
                with client_file_lock.file_lock(lock_path):
                    events.append("a_enter")
                    entered.set()
                    time.sleep(0.08)
                    events.append("a_exit")

            def worker_b():
                entered.wait(timeout=2.0)
                with client_file_lock.file_lock(lock_path):
                    events.append("b_enter")
                    events.append("b_exit")

            with patch.object(client_file_lock, "fcntl", None):
                ta = threading.Thread(target=worker_a)
                tb = threading.Thread(target=worker_b)
                ta.start()
                tb.start()
                ta.join(timeout=3.0)
                tb.join(timeout=3.0)

            self.assertEqual(["a_enter", "a_exit", "b_enter", "b_exit"], events)


class ClientZipappPathTests(unittest.TestCase):
    """单文件 zipapp（MyRecord.pyz）运行时，配置与状态文件指向 .pyz 同级目录。"""

    def test_zipapp_paths_point_next_to_pyz_archive(self):
        import zipimport

        class _FakeZipImporter(zipimport.zipimporter):
            def __init__(self, archive: str):
                self.archive = archive

        with tempfile.TemporaryDirectory() as tmp:
            pyz = Path(tmp) / "MyRecord.pyz"
            fake_loader = _FakeZipImporter(str(pyz))
            with patch.dict(client_config.__dict__, {"__loader__": fake_loader}):
                self.assertEqual(pyz.resolve().parent / "config.yaml", client_config.config_path())
                self.assertEqual(pyz.resolve().parent / "outbox.json", client_sync._outbox_path())
            self.assertFalse(hasattr(client_sync, "_state_path"))
            self.assertFalse(hasattr(client_sync, "_read_state"))
            self.assertFalse(hasattr(client_sync, "_save_state"))
            self.assertFalse(hasattr(client_sync.SyncClient, "flush_pending_loop"))
            self.assertFalse(hasattr(client_sync.SyncClient, "pull"))


class ClientMainTests(unittest.TestCase):
    def test_main_returns_run_interactive_exit_code(self):
        with patch.object(client_main, "run_interactive", return_value=2) as run:
            rc = client_main.main()
        self.assertEqual(2, rc)
        run.assert_called_once_with()

    def test_main_returns_zero_on_normal_exit(self):
        with patch.object(client_main, "run_interactive", return_value=0) as run:
            self.assertEqual(0, client_main.main())
        run.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()

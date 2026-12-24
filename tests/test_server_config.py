"""服务端配置读取（server/config.py）：默认值、server 段合并、路径解析。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import config


class ServerConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_load_returns_defaults_when_no_config_file(self):
        missing = self.root / "no-config.yaml"
        with patch.object(config, "config_path", return_value=missing):
            value = config.load()

        server = value["server"]
        self.assertEqual((missing.parent / "data").resolve(), server["data_dir"])
        self.assertNotIn("host", server)
        self.assertNotIn("port", server)
        self.assertNotIn("tls", server)
        self.assertEqual({}, value["raw"])

    def test_load_merges_server_section_from_yaml(self):
        config_file = self.root / "config.yaml"
        config_file.write_text(
            "server:\n  data_dir: /abs/data\n",
            encoding="utf-8",
        )
        with patch.object(config, "config_path", return_value=config_file):
            value = config.load()

        server = value["server"]
        self.assertEqual(Path("/abs/data"), server["data_dir"])
        self.assertEqual({"server": {"data_dir": "/abs/data"}}, value["raw"])

    def test_load_resolves_relative_data_dir_to_config_parent(self):
        config_file = self.root / "config.yaml"
        config_file.write_text(
            "server:\n  data_dir: ./data\n", encoding="utf-8"
        )
        with patch.object(config, "config_path", return_value=config_file):
            value = config.load()

        self.assertEqual((self.root / "data").resolve(), value["server"]["data_dir"])

    def test_load_malformed_yaml_falls_back_to_defaults(self):
        config_file = self.root / "config.yaml"
        config_file.write_text("server: [unclosed\n", encoding="utf-8")
        with patch.object(config, "config_path", return_value=config_file):
            value = config.load()

        self.assertEqual((self.root / "data").resolve(), value["server"]["data_dir"])

    def test_load_ignores_non_server_top_level_sections(self):
        config_file = self.root / "config.yaml"
        config_file.write_text(
            "other: true\nclient: {x: 1}\n", encoding="utf-8"
        )
        with patch.object(config, "config_path", return_value=config_file):
            value = config.load()

        self.assertEqual((self.root / "data").resolve(), value["server"]["data_dir"])
        self.assertEqual({"other": True, "client": {"x": 1}}, value["raw"])

    def test_zipapp_paths_resolve_next_to_server_pyz(self):
        import zipimport

        from server.ai import settings as ai_settings
        from server.hub import backup as hub_backup

        class _FakeZipImporter(zipimport.zipimporter):
            def __init__(self, archive: str):
                self.archive = archive

        pyz = self.root / "my-record" / "MyRecord-server.pyz"
        fake_loader = _FakeZipImporter(str(pyz))
        with patch.dict(config.__dict__, {"__loader__": fake_loader}):
            self.assertTrue(config.is_zipapp())
            self.assertEqual(pyz.resolve(), config.zipapp_path())
            self.assertEqual(pyz.resolve().parent, config.server_home())
            self.assertEqual(pyz.resolve().parent / "config.yaml", config.config_path())
            self.assertEqual(pyz.resolve().parent / "config.yaml", ai_settings._get_config_path())
            self.assertEqual(pyz.resolve().parent / "backups", hub_backup.default_backup_dir())


if __name__ == "__main__":
    unittest.main()

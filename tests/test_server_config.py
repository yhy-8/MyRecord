"""服务端唯一配置模块（server/config.py）：路径推导、zipapp 与单模型校验测试。"""

import tempfile
import unittest
import zipimport
from pathlib import Path
from unittest.mock import patch

from server import config
from server.hub import backup as hub_backup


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

        expected_data = (missing.parent / "data").resolve()
        self.assertEqual(expected_data, value["server"]["data_dir"])
        self.assertEqual(expected_data / "Records", value["paths"]["records_dir"])
        self.assertEqual(expected_data / "AnalysisReports", value["paths"]["analysis_dir"])
        self.assertEqual(expected_data / "Log", value["paths"]["log_dir"])
        self.assertEqual({}, value["raw"])

    def test_load_merges_server_data_dir_and_derives_subpaths(self):
        config_file = self.root / "config.yaml"
        config_file.write_text("server:\n  data_dir: /abs/data\n", encoding="utf-8")
        with patch.object(config, "config_path", return_value=config_file):
            value = config.load()

        self.assertEqual(Path("/abs/data"), value["server"]["data_dir"])
        self.assertEqual(Path("/abs/data/Records"), value["paths"]["records_dir"])
        self.assertEqual(Path("/abs/data/AnalysisReports"), value["paths"]["analysis_dir"])
        self.assertEqual(Path("/abs/data/Log"), value["paths"]["log_dir"])

    def test_load_malformed_or_non_object_yaml_falls_back_to_defaults(self):
        config_file = self.root / "config.yaml"
        for content in ("server: [unclosed\n", "[]\n"):
            config_file.write_text(content, encoding="utf-8")
            with patch.object(config, "config_path", return_value=config_file):
                value = config.load()
            self.assertEqual((self.root / "data").resolve(), value["server"]["data_dir"])

    def test_zipapp_paths_resolve_next_to_server_pyz(self):
        class _FakeZipImporter(zipimport.zipimporter):
            def __init__(self, archive: str):
                self.archive = archive

        pyz = self.root / "my-record" / "MyRecord-server.pyz"
        fake_loader = _FakeZipImporter(str(pyz))
        with patch.dict(config.__dict__, {"__loader__": fake_loader}):
            self.assertEqual(pyz.resolve(), config.zipapp_path())
            self.assertEqual(pyz.resolve().parent, config.server_home())
            self.assertEqual(pyz.resolve().parent / "config.yaml", config.config_path())
            self.assertEqual(pyz.resolve().parent / "backups", hub_backup.default_backup_dir())


class ServerModelConfigTests(unittest.TestCase):
    def test_single_model_defaults_name_from_model_id(self):
        model = config.get_model(
            {
                "model": {
                    "model_id": "deepseek-chat",
                    "api_url": "https://api.deepseek.com/chat/completions",
                    "api_key": "sk-test",
                }
            }
        )
        self.assertEqual("deepseek-chat", model["name"])
        self.assertEqual("deepseek-chat", model["model_id"])

    def test_missing_or_malformed_model_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "未配置 model"):
            config.get_model({})
        with self.assertRaisesRegex(RuntimeError, "未配置 model"):
            config.get_model({"models": [{"name": "m1"}]})
        with self.assertRaisesRegex(RuntimeError, "model 必须是对象"):
            config.get_model({"model": "bad"})

    def test_reasoning_effort_must_be_string(self):
        model = config.get_model({"model": {"model_id": "m", "reasoning_effort": "high"}})
        self.assertEqual("high", model["reasoning_effort"])
        with self.assertRaisesRegex(RuntimeError, "reasoning_effort 必须是字符串"):
            config.get_model({"model": {"model_id": "m", "reasoning_effort": 123}})


if __name__ == "__main__":
    unittest.main()

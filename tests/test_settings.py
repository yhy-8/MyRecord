import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.ai import settings


class ModelSettingsTests(unittest.TestCase):
    def test_source_config_remains_at_server_root(self):
        self.assertEqual(
            Path(settings.__file__).resolve().parent.parent / "config.yaml",
            settings._get_config_path(),
        )

    def test_config_loader_rejects_non_object_root(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.yaml"
            config_path.write_text("[]\n", encoding="utf-8")
            with patch.object(
                settings, "_get_config_path", return_value=config_path
            ), self.assertRaisesRegex(RuntimeError, "顶层必须是对象"):
                settings._load_config()

    def test_single_model_defaults_name_from_model_id(self):
        with patch.object(
            settings,
            "CONFIG",
            {
                "model": {
                    "model_id": "deepseek-chat",
                    "api_url": "https://api.deepseek.com/chat/completions",
                    "api_key": "sk-test",
                }
            },
        ):
            model = settings.ModelConfig.get_model()

        self.assertEqual("deepseek-chat", model["name"])
        self.assertEqual("deepseek-chat", model["model_id"])

    def test_legacy_models_list_is_rejected_clearly(self):
        with patch.object(
            settings,
            "CONFIG",
            {"models": [{"name": "m1"}]},
        ), self.assertRaisesRegex(RuntimeError, "单一 model 对象"):
            settings.ModelConfig.get_model()

    def test_missing_or_malformed_model_is_rejected(self):
        with patch.object(settings, "CONFIG", {}), self.assertRaisesRegex(
            RuntimeError, "未配置 model"
        ):
            settings.ModelConfig.get_model()

        with patch.object(
            settings, "CONFIG", {"model": "bad"}
        ), self.assertRaisesRegex(RuntimeError, "model 必须是对象"):
            settings.ModelConfig.get_model()

    def test_deepseek_json_mode_must_be_explicit(self):
        raw_model = {
            "name": "deepseek",
            "api_url": "https://api.deepseek.com/chat/completions",
        }
        with patch.object(settings, "CONFIG", {"model": raw_model}):
            effective = settings.ModelConfig.get_model()

        self.assertNotIn("json_mode", effective)
        self.assertNotIn("max_tokens", effective)
        self.assertNotIn("json_mode", raw_model)

    def test_config_warnings_explain_provider_defaults(self):
        with patch.object(
            settings,
            "CONFIG",
            {
                "model": {
                    "name": "deepseek",
                    "api_url": "https://api.deepseek.com/chat/completions",
                }
            },
        ):
            warnings = settings.configuration_warnings()

        message = " ".join(warnings)
        self.assertIn("json_mode", message)

    def test_config_warnings_cover_missing_api_key(self):
        with patch.object(
            settings,
            "CONFIG",
            {
                "model": {
                    "name": "deepseek",
                    "api_url": "https://api.deepseek.com/chat/completions",
                    "api_key": None,
                },
                "automation": {"enabled": True, "weekly_report": True},
            },
        ):
            message = " ".join(settings.configuration_warnings())

        self.assertIn("api_key 为空", message)

    def test_configuration_warnings_handle_malformed_model(self):
        with patch.object(settings, "CONFIG", {"model": "bad"}):
            message = " ".join(settings.configuration_warnings())

        self.assertIn("model 必须是对象", message)

    def test_configuration_warnings_reject_invalid_urls(self):
        with patch.object(
            settings,
            "CONFIG",
            {
                "model": {
                    "name": "bad-url",
                    "api_url": "http://[",
                    "api_key": "configured",
                }
            },
        ):
            message = " ".join(settings.configuration_warnings())

        self.assertIn("api_url 无效", message)

    def test_no_retry_policy_or_multi_model_select(self):
        self.assertFalse(hasattr(settings, "retry_policy"))
        self.assertFalse(hasattr(settings.ModelConfig, "select"))
        self.assertFalse(hasattr(settings.ModelConfig, "models"))

    def test_reasoning_effort_must_be_string(self):
        with patch.object(
            settings,
            "CONFIG",
            {"model": {"model_id": "m", "reasoning_effort": "high"}},
        ):
            self.assertEqual("high", settings.ModelConfig.get_model()["reasoning_effort"])

        with patch.object(
            settings,
            "CONFIG",
            {"model": {"model_id": "m", "reasoning_effort": 123}},
        ), self.assertRaisesRegex(RuntimeError, "reasoning_effort 必须是字符串"):
            settings.ModelConfig.get_model()


if __name__ == "__main__":
    unittest.main()

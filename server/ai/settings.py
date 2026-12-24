"""配置、目录和单模型配置。

该模块只负责运行配置，不包含日记、模型请求或分析业务。
"""

import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .. import config as server_config


ModelDict = dict[str, Any]


def is_valid_http_url(value: object) -> bool:
    text = str(value or "").strip()
    if re.search(r"[\x00-\x20\x7f]", text):
        return False
    try:
        parts = urlsplit(text)
        hostname = parts.hostname
    except ValueError:
        return False
    return parts.scheme.casefold() in {"http", "https"} and bool(hostname)


def _get_config_path() -> Path:
    """获取 config.yaml 路径；打包（PyInstaller）运行时指向 exe 同级目录。"""
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).parent
    else:
        base = Path(__file__).resolve().parent.parent
    return base / "config.yaml"


def _load_config() -> dict:
    config_path = _get_config_path()
    if not config_path.exists():
        return {}
    with config_path.open("r", encoding="utf-8") as file:
        value = yaml.safe_load(file)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise RuntimeError("config.yaml 顶层必须是对象")
    return value


CONFIG = _load_config()
CONFIG_DIR = _get_config_path().parent


def _configured_path(key: str, default: str | Path) -> Path:
    value = CONFIG.get(key, default)
    if isinstance(value, Path):
        # 默认值已是绝对路径（见下方 _SERVER_DATA_DIR 推导），直接使用。
        return value
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"config.yaml 中 {key} 必须是非空路径字符串")
    path = Path(value)
    return path if path.is_absolute() else CONFIG_DIR / path


# AI 数据空间默认与 server.config 的 data_dir 同根：diary/报告/日志都放在 data/ 下，
# 与同步所用的 Records（含单文件垃圾桶 trash.md）一致，避免「数据空间」分裂成多处。
_SERVER_DATA_DIR = server_config.load()["server"]["data_dir"]

DIARY_DIR = _configured_path("diary_dir", _SERVER_DATA_DIR / "Records")
ANALYSIS_DIR = _configured_path("analysis_dir", _SERVER_DATA_DIR / "AnalysisReports")
LOG_DIR = _configured_path("log_dir", _SERVER_DATA_DIR / "Log")
if DIARY_DIR.resolve() == ANALYSIS_DIR.resolve():
    raise RuntimeError("config.yaml 中 diary_dir 与 analysis_dir 不能相同")
DIARY_DIR.mkdir(parents=True, exist_ok=True)


class ModelConfig:
    """统一管理单一 OpenAI 兼容模型配置。"""

    @classmethod
    def get_model(cls) -> ModelDict:
        if "models" in CONFIG and "model" not in CONFIG:
            raise RuntimeError(
                "config.yaml 已不再支持多模型 models 列表，请改为单一 model 对象"
            )
        raw = CONFIG.get("model")
        if raw is None:
            raise RuntimeError("config.yaml 中未配置 model")
        if not isinstance(raw, dict):
            raise RuntimeError("config.yaml 中 model 必须是对象")
        model = dict(raw)
        name = model.get("name")
        model_id = model.get("model_id")
        if name is not None and not isinstance(name, str):
            raise RuntimeError("config.yaml 中 model.name 必须是字符串")
        if model_id is not None and not isinstance(model_id, str):
            raise RuntimeError("config.yaml 中 model.model_id 必须是字符串")
        if not (str(name or "").strip() or str(model_id or "").strip()):
            raise RuntimeError("config.yaml 中 model 必须包含非空 model_id 或 name")
        if not str(name or "").strip():
            model["name"] = str(model_id).strip()
        if "api_url" in model and not isinstance(model["api_url"], str):
            raise RuntimeError("config.yaml 中 model.api_url 必须是字符串")
        if model.get("api_key") is not None and not isinstance(
            model["api_key"], str
        ):
            raise RuntimeError("config.yaml 中 model.api_key 必须是字符串")
        if "json_mode" in model and not isinstance(model["json_mode"], bool):
            raise RuntimeError("config.yaml 中 model.json_mode 必须是布尔值")
        if model.get("reasoning_effort") is not None and not isinstance(
            model["reasoning_effort"], str
        ):
            raise RuntimeError("config.yaml 中 model.reasoning_effort 必须是字符串")
        return model


def configuration_warnings() -> list[str]:
    """Return actionable configuration warnings without exposing secrets."""
    warnings = []
    try:
        active_model = ModelConfig.get_model()
    except RuntimeError as error:
        warnings.append(str(error))
        active_model = None

    if active_model is not None:
        try:
            hostname = urlsplit(str(active_model.get("api_url", ""))).hostname or ""
        except ValueError:
            hostname = ""
        if hostname.casefold() == "api.deepseek.com" and "json_mode" not in active_model:
            warnings.append(
                f"模型 {active_model['name']} 缺少 json_mode；"
                "请在 config.yaml 中显式声明是否启用 JSON Output。"
            )
        api_url = str(active_model.get("api_url") or "").strip()
        if not is_valid_http_url(api_url):
            detail = "为空" if not api_url else "无效"
            warnings.append(
                f"模型 {active_model.get('name', '未命名')} 的 api_url {detail}，"
                "总结和报告暂时无法生成。"
            )
        if not str(active_model.get("api_key") or "").strip():
            warnings.append(
                f"模型 {active_model.get('name', '未命名')} 的 api_key 为空，"
                "总结和报告暂时无法生成。"
            )

    automation = CONFIG.get("automation", {})
    if not isinstance(automation, dict):
        warnings.append("config.yaml 中 automation 必须是对象")
    else:
        for key in ("enabled", "daily_summary", "weekly_report", "monthly_report"):
            if key in automation and not isinstance(automation[key], bool):
                warnings.append(f"config.yaml 中 automation.{key} 必须是布尔值")
    return warnings

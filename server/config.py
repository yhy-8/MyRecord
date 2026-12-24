"""服务端唯一配置模块：运行根目录推导（源码 / zipapp）、数据目录、单一模型与自动任务校验。

设计约束：
- 模块导入阶段零磁盘 I/O、零第三方依赖导入、零建目录副作用；
- `Records/`、`AnalysisReports/`、`Log/` 默认自动派生自 `server.data_dir`，
  避免同步层与 AI 层目录分裂（也兼容显式配置的 `diary_dir`/`analysis_dir`/`log_dir`）；
- 单一模型对象 `model`（拒绝旧版 `models` 列表），失败重试策略固定内置、不可配置。
"""

import re
import zipimport
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ModelDict = dict[str, Any]

_DEFAULTS = {
    "data_dir": "./data",
}


def zipapp_path() -> Path | None:
    """若当前以单文件 zipapp（MyRecord-server.pyz）运行，返回其绝对路径；否则返回 None。"""
    loader = globals().get("__loader__")
    if isinstance(loader, zipimport.zipimporter):
        return Path(loader.archive).resolve()
    return None


def is_zipapp() -> bool:
    return zipapp_path() is not None


def server_home() -> Path:
    """服务端运行根目录（存放 config.yaml、data/、backups/）。"""
    archive = zipapp_path()
    if archive is not None:
        return archive.parent
    return Path(__file__).resolve().parent


def config_path() -> Path:
    return server_home() / "config.yaml"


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


def _is_absolute_path(p: Path) -> bool:
    """POSIX 根路径（如 `/abs/data`）在 Windows 上无盘符也应视作绝对路径，不做重定位。"""
    return p.is_absolute() or (bool(p.root) and not p.drive)


def _resolve_path(raw: object, base: Path) -> Path:
    p = Path(str(raw))
    return p if _is_absolute_path(p) else (base / p).resolve()


def load_raw(*, strict: bool = False) -> dict:
    """读取服务端 config.yaml 顶层对象。

    ``strict=False``（默认）：YAML 损坏或顶层非对象时回退空 dict，保证同步与部署不崩；
    ``strict=True``：顶层非对象时抛 ``RuntimeError``（供配置检查使用）。
    """
    import yaml

    path = config_path()
    if not path.exists():
        return {}
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        if strict:
            raise RuntimeError("config.yaml YAML 语法无效")
        return {}
    if value is None:
        return {}
    if not isinstance(value, dict):
        if strict:
            raise RuntimeError("config.yaml 顶层必须是对象")
        return {}
    return value


def load() -> dict:
    """加载完整服务端配置：``{server, paths, raw}``。"""
    raw = load_raw(strict=False)
    server_section = raw.get("server") if isinstance(raw.get("server"), dict) else {}
    base = config_path().parent
    data_dir = _resolve_path(server_section.get("data_dir", _DEFAULTS["data_dir"]), base)

    def _sub_path(key: str, default: Path) -> Path:
        if key not in raw:
            return default
        val = raw[key]
        if not isinstance(val, str) or not val.strip():
            raise RuntimeError(f"config.yaml 中 {key} 必须是非空路径字符串")
        return _resolve_path(val, base)

    records_dir = _sub_path("diary_dir", data_dir / "Records")
    analysis_dir = _sub_path("analysis_dir", data_dir / "AnalysisReports")
    log_dir = _sub_path("log_dir", data_dir / "Log")
    if records_dir.resolve() == analysis_dir.resolve():
        raise RuntimeError("config.yaml 中 diary_dir 与 analysis_dir 不能相同")

    return {
        "server": {"data_dir": data_dir},
        "paths": {
            "data_dir": data_dir,
            "records_dir": records_dir,
            "analysis_dir": analysis_dir,
            "log_dir": log_dir,
        },
        "raw": raw,
    }


def get_model(raw: dict | None = None) -> ModelDict:
    """校验并返回唯一的 OpenAI 兼容模型配置对象。"""
    cfg = load_raw(strict=False) if raw is None else raw
    if not isinstance(cfg, dict):
        raise RuntimeError("config.yaml 顶层必须是对象")
    if "models" in cfg and "model" not in cfg:
        raise RuntimeError("config.yaml 已不再支持多模型 models 列表，请改为单一 model 对象")
    raw_model = cfg.get("model")
    if raw_model is None:
        raise RuntimeError("config.yaml 中未配置 model")
    if not isinstance(raw_model, dict):
        raise RuntimeError("config.yaml 中 model 必须是对象")
    model = dict(raw_model)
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
    if model.get("api_key") is not None and not isinstance(model["api_key"], str):
        raise RuntimeError("config.yaml 中 model.api_key 必须是字符串")
    if "json_mode" in model and not isinstance(model["json_mode"], bool):
        raise RuntimeError("config.yaml 中 model.json_mode 必须是布尔值")
    if model.get("reasoning_effort") is not None and not isinstance(
        model["reasoning_effort"], str
    ):
        raise RuntimeError("config.yaml 中 model.reasoning_effort 必须是字符串")
    return model


def automation_config(raw: dict | None = None) -> dict:
    """读取自动任务配置段（非对象时返回 None 交由调用方记错）。"""
    cfg = load_raw(strict=False) if raw is None else raw
    return cfg.get("automation", {}) if isinstance(cfg, dict) else {}


def configuration_warnings(raw: dict | None = None) -> list[str]:
    """返回可操作的配置诊断警告（绝不泄露 api_key）。"""
    cfg = load_raw(strict=False) if raw is None else raw
    warnings: list[str] = []
    try:
        active_model = get_model(cfg)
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

    automation = cfg.get("automation", {}) if isinstance(cfg, dict) else {}
    if not isinstance(automation, dict):
        warnings.append("config.yaml 中 automation 必须是对象")
    else:
        for key in ("enabled", "daily_summary", "weekly_report", "monthly_report"):
            if key in automation and not isinstance(automation[key], bool):
                warnings.append(f"config.yaml 中 automation.{key} 必须是布尔值")
    return warnings

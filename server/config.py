"""服务端唯一配置模块：运行根目录推导（源码 / zipapp）、数据目录与单一模型校验。

设计约束：
- 模块导入阶段零磁盘 I/O、零第三方依赖导入、零建目录副作用；
- `Records/`、`AnalysisReports/`、`Log/` 统一派生自 `server.data_dir`；
- 单一模型对象 `model`，失败重试策略固定内置、不可配置。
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


def load_raw() -> dict:
    """读取服务端 config.yaml 顶层对象；缺失或损坏时回退空 dict，保证同步与部署不崩。"""
    import yaml

    path = config_path()
    if not path.exists():
        return {}
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        return {}
    return value if isinstance(value, dict) else {}


def load() -> dict:
    """加载完整服务端配置：``{server, paths, raw}``。"""
    raw = load_raw()
    server_section = raw.get("server") if isinstance(raw.get("server"), dict) else {}
    base = config_path().parent
    data_dir = _resolve_path(server_section.get("data_dir", _DEFAULTS["data_dir"]), base)

    return {
        "server": {"data_dir": data_dir},
        "paths": {
            "data_dir": data_dir,
            "records_dir": data_dir / "Records",
            "analysis_dir": data_dir / "AnalysisReports",
            "log_dir": data_dir / "Log",
        },
        "raw": raw,
    }


def get_model(raw: dict | None = None) -> ModelDict:
    """校验并返回唯一的 OpenAI 兼容模型配置对象。"""
    cfg = load_raw() if raw is None else raw
    if not isinstance(cfg, dict):
        raise RuntimeError("config.yaml 顶层必须是对象")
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
    if model.get("reasoning_effort") is not None and not isinstance(
        model["reasoning_effort"], str
    ):
        raise RuntimeError("config.yaml 中 model.reasoning_effort 必须是字符串")
    return model

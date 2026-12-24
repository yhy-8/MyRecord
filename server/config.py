"""服务端配置：运行根目录推导（兼容源码与单文件 zipapp）、数据目录与 AI 模型配置。"""

import zipimport
from pathlib import Path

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
    """服务端运行根目录（存放 config.yaml、data/、backups/）。

    - 单文件 zipapp（MyRecord-server.pyz）：.pyz 所在目录；
    - 源码运行：server/ 目录本身。
    """
    archive = zipapp_path()
    if archive is not None:
        return archive.parent
    return Path(__file__).resolve().parent


def config_path() -> Path:
    return server_home() / "config.yaml"


def _is_absolute_path(p: Path) -> bool:
    """Absolute as configured: has a drive, or is a POSIX-root path such as
    '/abs/data' (no drive) which Windows would otherwise treat as relative and
    re-base onto the config directory.  Such paths are honored unchanged."""
    return p.is_absolute() or (bool(p.root) and not p.drive)


def _merge(base: dict, extra: dict) -> dict:
    result = dict(base)
    result.update(extra or {})
    return result


def load() -> dict:
    # yaml 是服务端唯一的第三方依赖，仅在实际读取 config.yaml 时导入；
    # 这样源码模式下 `python -m server.main deploy` 仍可在未装依赖的默认环境中自举建 venv。
    import yaml

    path = config_path()
    server = {}
    value = {}
    if path.exists():
        try:
            value = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            value = {}
        if isinstance(value, dict) and isinstance(value.get("server"), dict):
            server = value["server"]
    merged = _merge(_DEFAULTS, server)
    data_dir = Path(str(merged["data_dir"]))
    if _is_absolute_path(data_dir):
        merged["data_dir"] = data_dir
    else:
        merged["data_dir"] = (config_path().parent / data_dir).resolve()
    return {"server": merged, "raw": value if isinstance(value, dict) else {}}

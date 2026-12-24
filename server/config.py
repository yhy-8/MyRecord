"""服务端配置：数据目录与 AI 模型配置。"""

from pathlib import Path

_DEFAULTS = {
    "data_dir": "./data",
}


def config_path() -> Path:
    return Path(__file__).resolve().parent / "config.yaml"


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
    # yaml 是第三方依赖，仅在实际读取 config.yaml 时才导入；
    # 这样 `python -m server.main deploy` 可以在未装依赖的默认环境下启动自举（见 main._command_deploy）。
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

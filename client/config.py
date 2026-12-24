"""客户端配置：SSH 连接（config/direct 两种模式）、本地数据目录与设备名。"""

import re
import sys
from pathlib import Path

import yaml

from .atomic_write import atomic_write

_SSH_CONFIG_DEFAULTS = {
    "host": "",
}

_SSH_DIRECT_DEFAULTS = {
    "host": "",
    "port": 22,
    "user": "",
    "identity": "",
}

_SSH_DEFAULTS = {
    "mode": "config",
    "remote_dir": "",
    "config": _SSH_CONFIG_DEFAULTS,
    "direct": _SSH_DIRECT_DEFAULTS,
}

_DEFAULTS = {
    "ssh": _SSH_DEFAULTS,
    "records_dir": "../Records",
    "analysis_dir": "../AnalysisReports",
    "device_name": "",
}


def config_path() -> Path:
    """返回客户端 config.yaml 路径。

    PyInstaller 单文件 exe 运行时，__file__ 指向临时解压目录 _MEIPASS，退出即被删除；
    因此打包后优先读 exe 同级目录的 config.yaml，保证配置可改、数据目录持久。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "config.yaml"
    return Path(__file__).resolve().parent / "config.yaml"


def _resolve_path(raw: str, base: Path) -> Path:
    p = Path(raw).expanduser()
    return ((base / p) if not p.is_absolute() else p).resolve()


def load() -> dict:
    path = config_path()
    raw = {}
    if path.exists():
        try:
            value = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            value = {}
        if isinstance(value, dict) and isinstance(value.get("client"), dict):
            raw = value["client"]

    base = config_path().parent

    # 合并 SSH 段（严格区分 mode: "config" 与 mode: "direct" 两种子段）。
    raw_ssh = raw.get("ssh") if isinstance(raw.get("ssh"), dict) else {}
    raw_ssh_cfg = (
        raw_ssh.get("config") if isinstance(raw_ssh.get("config"), dict) else {}
    )
    raw_ssh_direct = (
        raw_ssh.get("direct") if isinstance(raw_ssh.get("direct"), dict) else {}
    )

    ssh_cfg = {
        "host": str(raw_ssh_cfg.get("host") or "").strip(),
    }
    direct_identity = str(raw_ssh_direct.get("identity") or "").strip()
    if direct_identity:
        direct_identity = str(_resolve_path(direct_identity, base))
    ssh_direct = {
        "host": str(raw_ssh_direct.get("host") or "").strip(),
        "port": raw_ssh_direct.get("port", _SSH_DIRECT_DEFAULTS["port"]),
        "user": str(raw_ssh_direct.get("user") or "").strip(),
        "identity": direct_identity,
    }
    ssh_merged = {
        "mode": str(raw_ssh.get("mode") or _SSH_DEFAULTS["mode"]).strip().lower(),
        "remote_dir": str(raw_ssh.get("remote_dir") or "").strip(),
        "config": ssh_cfg,
        "direct": ssh_direct,
    }

    records_raw = str(raw.get("records_dir", _DEFAULTS["records_dir"]))
    analysis_raw = str(raw.get("analysis_dir", _DEFAULTS["analysis_dir"]))
    device_name = str(raw.get("device_name") or "").strip()

    merged = {
        "ssh": ssh_merged,
        "records_dir": _resolve_path(records_raw, base),
        "analysis_dir": _resolve_path(analysis_raw, base),
        "device_name": device_name,
    }
    return {"client": merged}


_CLIENT_SECTION = re.compile(r"(?m)^client:[ \t]*(?:#.*)?$")


def _set_client_scalar(key: str, value: str) -> None:
    """把 config.yaml 的 ``client.<key>`` 设为 ``value``（尽量保留原有注释）。

    文件不存在时按当前生效配置新建一个最小 config.yaml。无该行时插到 ``client:``
    段首，避免追加到文件末尾落到别的顶层段下。
    """
    path = config_path()
    quoted = f'"{value}"'
    if path.exists():
        text = path.read_text(encoding="utf-8")
        line = re.compile(rf"(?m)^(  {re.escape(key)}:\s*)(.*?)(\s*#.*)?$")
        new_text, count = line.subn(
            lambda match: f"{match.group(1)}{quoted}{match.group(3) or ''}", text, count=1
        )
        if count == 0:
            section = _CLIENT_SECTION.search(text)
            if section:
                at = section.end()
                new_text = text[:at] + f"\n  {key}: {quoted}" + text[at:]
            else:
                new_text = text.rstrip("\n") + f"\nclient:\n  {key}: {quoted}\n"
        atomic_write(path, new_text)
        return
    atomic_write(path, f"client:\n  {key}: {quoted}\n")


def set_device_name(value: str) -> None:
    """把 config.yaml 的 ``client.device_name`` 设为 ``value``（空串=回到本机名）。"""
    _set_client_scalar("device_name", value)

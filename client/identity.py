"""客户端本地设备身份。

设备身份由客户端自报（默认本机名，可用 ``/name`` 自定义并持久化到 config.yaml），
每条记录都会带上这个设备名，便于多端记录时区分来源。
"""

import re
import socket

from . import config


# 渲染进日记的 `[设备名]` 标签，限定为 1-64 个安全半角字符（字母/数字/空格/._-）。
_DEVICE_NAME_RE = re.compile(r"^[0-9A-Za-z._ -]{1,64}$")


def _hostname() -> str:
    """读取本机名（如 Windows 的电脑名 MK8、手机默认名 vivo y78）。"""
    try:
        name = socket.gethostname()
    except OSError:
        name = ""
    return (name or "").strip() or "device"


def normalize_device_name(value: str) -> str | None:
    """把用户输入规范成合法设备名；不合法（含非 ASCII / 控制字符 / 过长）返回 None。"""
    name = (value or "").strip()
    return name if _DEVICE_NAME_RE.fullmatch(name) else None


def device_name() -> str:
    """设备名：优先用 ``/name`` 自定义并持久化在 config.yaml 的名字，否则用本机名。"""
    custom = config.load()["client"].get("device_name")
    name = str(custom).strip() if custom else ""
    return name or _hostname()

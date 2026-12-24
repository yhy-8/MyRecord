"""客户端本地设备身份与条目标识。

设备身份由客户端自报（默认本机名，可用 ``/name`` 自定义并持久化到 config.yaml），
每条记录都会带上这个设备名，便于多端记录时区分来源。

entry_id 就是**写入的毫秒级时间戳字符串**（epoch ms）：``entry_id == str(ts)``。
去重、删除、排序都直接按时间戳比对：同一毫秒即同一条记录。时间戳本身不含时区
（epoch 是 UTC 绝对时间），展示时固定按 UTC+8 换算成分钟级 ``HH:MM``。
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


def make_entry_id(ts: int) -> str:
    """条目标识 = 写入毫秒时间戳字符串（时间戳即 id）。

    去重 / 删除都直接按时间戳比对：同一写入毫秒即同一条，离线重推不会重复入库。
    """
    return str(int(ts))

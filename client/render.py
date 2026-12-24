"""日记文件格式：客户端本地渲染（标记常量 + 逐块渲染）。

每天一个 `Records/YYYY-MM-DD.md` 容器。每条记录前带一个隐藏的
`<!-- myrecord-time:<毫秒时间戳> -->` 标记，删除位置写
`<!-- myrecord-tombstone-time:<毫秒时间戳> -->` 占位（不含正文）。
毫秒时间戳 `ts` 即条目的唯一标识。`<summary>` 区域由服务端独占写。

客户端与服务端严格分离、各自独立部署：本文件由客户端独立内置，
与 `server/hub/render.py` 逻辑一致、互不引用。
"""

import datetime

ENTRY_MARKER_PREFIX = "<!-- myrecord-time:"
DEVICE_MARKER_PREFIX = "<!-- myrecord-device:"
TOMBSTONE_MARKER_PREFIX = "<!-- myrecord-tombstone-time:"

DEFAULT_SUMMARY = "暂无今日总结。"

# 展示/分组统一时区：epoch 是无时区的绝对时间，记录时间统一按 UTC+8 展示。
_UTC8 = datetime.timezone(datetime.timedelta(hours=8))


def _fmt_hhmm(ts: int) -> str:
    dt = datetime.datetime.fromtimestamp(ts / 1000.0, tz=_UTC8)
    return f"{dt:%H:%M}"


def _single_line(text: str) -> str:
    """把正文压成严格单行（换行替换为空格），保证每条记录只占一行头部。"""
    return (text or "").replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()


def entry_block(entry: dict) -> str:
    """把一条 entry 渲染成文件中的一块（隐藏标记 + 记录行）。"""
    ts = int(entry["ts"])
    dev = (entry.get("device_id") or "").strip()
    hhmm = _fmt_hhmm(ts)
    text = _single_line(entry.get("text", ""))
    header = f"**{hhmm} [{dev}]:** {text}" if dev else f"**{hhmm}:** {text}"
    line = f"{ENTRY_MARKER_PREFIX}{ts} -->\n"
    if dev:
        line += f"{DEVICE_MARKER_PREFIX}{dev} -->\n"
    return line + header + "\n"


def tombstone_block(ts: int) -> str:
    """只写一行 tombstone 占位（不含正文）。"""
    return f"{TOMBSTONE_MARKER_PREFIX}{int(ts)} -->\n"


def day_header(date: str, summary: str = "") -> str:
    text = summary.strip() or DEFAULT_SUMMARY
    return f"# {date}\n\n<summary>\n{text}\n</summary>\n\n---\n## 原始记录流\n\n"

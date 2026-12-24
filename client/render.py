"""日记文件格式：客户端本地渲染（标记常量 + 逐块/整页渲染）。

每天仍是一个 `Records/YYYY-MM-DD.md` 容器。每条记录前带一个隐藏的
`<!-- myrecord-time:<毫秒时间戳> -->` 标记，删除位置写
`<!-- myrecord-tombstone-time:<时间戳> -->` 占位（不含正文）。这些标记在
Markdown 渲染中不可见，仅用于对账与去重。`<summary>` 区域由服务端独占写。

客户端与服务端**严格分离、各自独立部署**：本文件是客户端自带的本地渲染
（只含客户端本地写入所需的最小渲染帮助），与 `server/hub/render.py` 独立维护、
逻辑保持一致，不互相引用；历史日以整文件为准，不解析/不重排。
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
    """把正文压成严格单行（换行替换为空格），保证每条记录只占一行头部。

    这样一条记录在文件中恒为「隐藏标记 + 一条头行」，删除替换（tombstone）时
    才能按单行边界准确匹配，避免跨行正文残留孤儿行。"""
    return (text or "").replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()


def entry_block(entry: dict) -> str:
    """把一条 entry 渲染成文件中的一块（隐藏标记 + 记录行）。"""
    tag = (entry.get("tag") or "").strip()
    dev = (entry.get("device_id") or "").strip()
    hhmm = _fmt_hhmm(int(entry.get("ts", 0)))
    entry_id = entry["entry_id"]
    text = _single_line(entry.get("text", ""))
    if tag:
        header = f"**{hhmm} {tag}:** {text}"
    elif dev:
        header = f"**{hhmm} [{dev}]:** {text}"
    else:
        header = f"**{hhmm}:** {text}"
    line = f"{ENTRY_MARKER_PREFIX}{entry_id} -->\n"
    if dev:
        line += f"{DEVICE_MARKER_PREFIX}{dev} -->\n"
    return line + header + "\n"


def tombstone_block(entry_id: str) -> str:
    """只写一行 tombstone 占位（不含正文）。"""
    return f"{TOMBSTONE_MARKER_PREFIX}{entry_id} -->\n"


def day_header(date: str, summary: str = "") -> str:
    text = summary.strip() or DEFAULT_SUMMARY
    return f"# {date}\n\n<summary>\n{text}\n</summary>\n\n---\n## 原始记录流\n\n"

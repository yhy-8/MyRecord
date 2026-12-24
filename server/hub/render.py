"""日记文件格式：渲染与解析（服务端视角；客户端 `client/render.py` 独立内置同款渲染）。

每天一个 `Records/YYYY-MM-DD.md` 容器。每条记录前带一个隐藏的
`<!-- myrecord-time:<毫秒时间戳> -->` 标记，删除位置写
`<!-- myrecord-tombstone-time:<毫秒时间戳> -->` 占位（不含正文）。
毫秒时间戳 `ts` 即条目的唯一标识。`<summary>` 区域由服务端独占写。

历史日文件以整文件为准；AI 分析链路通过 `RECORD_PATTERN` 按天提取记录正文。
"""

import datetime
import re

ENTRY_MARKER_PREFIX = "<!-- myrecord-time:"
DEVICE_MARKER_PREFIX = "<!-- myrecord-device:"
TOMBSTONE_MARKER_PREFIX = "<!-- myrecord-tombstone-time:"

DEFAULT_SUMMARY = "暂无今日总结。"
_SUMMARY_RE = re.compile(r"<summary>(.*?)</summary>", re.DOTALL)

# 展示/分组统一时区：epoch 是无时区的绝对时间，记录时间统一按 UTC+8 展示。
_UTC8 = datetime.timezone(datetime.timedelta(hours=8))

# 块起始：条目标记或墓碑标记行（内含毫秒时间戳 ts）。
_BLOCK_START_RE = re.compile(
    r"^(<!-- (?:myrecord-time:|myrecord-tombstone-time:)(\d+) -->)",
    re.MULTILINE,
)

# 条目块：`<!-- myrecord-time:<ts> -->` + 可选设备标记 + `**HH:MM [dev]:** 正文`。
_ENTRY_BLOCK_RE = re.compile(
    r"^<!-- myrecord-time:(?P<ts>\d+) -->\n"
    r"(?:<!-- myrecord-device:(?P<devmark>[^>]+) -->\n)?"
    r"\*\*(?P<hhmm>\d{2}:\d{2})(?: \[(?P<dev>[^\n\]]*)\])?:\*\* ?(?P<text>.*)$",
    re.MULTILINE,
)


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


def extract_summary(text: str) -> str:
    """读取日记文本里的 `<summary>` 正文；缺失时返回占位符。"""
    match = _SUMMARY_RE.search(text)
    return match.group(1).strip() if match else "(无总结)"


def is_entry_block(block_text: str) -> bool:
    """块是否为活跃条目（而非墓碑占位）。"""
    return block_text.lstrip().startswith(ENTRY_MARKER_PREFIX)


def split_day_blocks(content: str) -> tuple[str, list[tuple[int, str]]]:
    """把日记文件拆成头部文本与 ``[(ts, block_text)]`` 块列表（原文保留）。"""
    matches = list(_BLOCK_START_RE.finditer(content))
    if not matches:
        return content, []
    header = content[: matches[0].start()]
    blocks: list[tuple[int, str]] = []
    for i, match in enumerate(matches):
        start = match.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(content)
        blocks.append((int(match.group(2)), content[start:end]))
    return header, blocks


def parse_entry_block(block: str, date: str) -> dict | None:
    """把一条条目块解析回 entry dict；非条目块（墓碑/畸形）返回 None。"""
    match = _ENTRY_BLOCK_RE.match(block.lstrip("\n"))
    if not match:
        return None
    device_id = (match.group("devmark") or match.group("dev") or "").strip()
    return {
        "ts": int(match.group("ts")),
        "device_id": device_id,
        "date": date,
        "text": match.group("text").strip(),
    }


def parse_day(content: str, date: str) -> tuple[str, list[dict], list[dict]]:
    """解析某日文件为 ``(头部, 活跃条目, 墓碑)``；以文件内容为准。"""
    header, blocks = split_day_blocks(content)
    entries: list[dict] = []
    tombstones: list[dict] = []
    for ts, block_text in blocks:
        parsed = parse_entry_block(block_text, date)
        if parsed is not None:
            entries.append(parsed)
        else:
            tombstones.append({"ts": ts, "date": date})
    return header, entries, tombstones


# 记录头行正则：供 AI 分析链路按天读取记录正文（见 ai/reports.py）。
# 正文在遇到下一条标记行或时间行处截止，标记注释不会混入正文。
RECORD_PATTERN = re.compile(
    r"^\*\*(\d{2}:\d{2})(?: [^\n]*?)?:\*\*\s?(.*?)"
    r"(?=^\*\*\d{2}:\d{2}(?: [^\n]*?)?:\*\*|^\s*<!--|\Z)",
    re.MULTILINE | re.DOTALL,
)

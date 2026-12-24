"""客户端本地日记：本地渲染 + 按天写入、删除与对账。

每天一个 `Records/YYYY-MM-DD.md` 容器。每条记录前带一个隐藏的
`<!-- myrecord-time:<毫秒时间戳> -->` 标记，删除位置写
`<!-- myrecord-tombstone-time:<毫秒时间戳> -->` 占位（不含正文）。
毫秒时间戳 `ts` 即条目的唯一标识；`<summary>` 区域由服务端独占写。

本地写入永不因同步失败回滚；对账（`apply_delta`）按 `ts` 补齐缺失条目、
按 tombstone 移除已删条目并把正文移入 `Records/trash.md`，保持时间有序。
"""

import datetime
import logging
import re

from . import config, render
from .atomic_write import atomic_write
from .file_lock import file_lock


logger = logging.getLogger(__name__)


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 展示/分组统一时区：epoch 是无时区的绝对时间，记录时间统一按 UTC+8 展示。
_UTC8 = datetime.timezone(datetime.timedelta(hours=8))

ENTRY_MARKER_PREFIX = render.ENTRY_MARKER_PREFIX
DEVICE_MARKER_PREFIX = render.DEVICE_MARKER_PREFIX
TOMBSTONE_MARKER_PREFIX = render.TOMBSTONE_MARKER_PREFIX
entry_block = render.entry_block
tombstone_block = render.tombstone_block
day_header = render.day_header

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


def _valid_iso_date(value: object) -> bool:
    """判断一个值是否为合法的 YYYY-MM-DD 日期（防止拼接文件名时路径穿越）。"""
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value):
        return False
    try:
        datetime.date.fromisoformat(value)
        return True
    except ValueError:
        return False


def today_utc8() -> str:
    """当前 UTC+8 自然日 YYYY-MM-DD（固定时区，非配置项）。"""
    return datetime.datetime.now(tz=_UTC8).date().isoformat()


def records_dir():
    return config.load()["client"]["records_dir"]


def day_path(date: str):
    return records_dir() / f"{date}.md"


def trash_path():
    """单文件垃圾桶 ``Records/trash.md``（全部已删正文，按时间戳排序，永不清理）。"""
    return records_dir() / "trash.md"


def ensure_day_file(date: str) -> None:
    path = day_path(date)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(day_header(date), encoding="utf-8")


# ---------- 本地写入与对账 ----------


def append_record(entry: dict) -> None:
    """把一条新记录本地写入当天文件（原子追加，永不回滚）。只写“今天”（UTC+8）。"""
    date = entry["date"]
    if date != today_utc8():
        logger.warning("append_record_expired skips date=%s ts=%s", date, entry.get("ts"))
        return
    with file_lock(records_dir() / ".journal.lock"):
        path = day_path(date)
        existing = (
            path.read_text(encoding="utf-8") if path.exists() else day_header(date)
        )
        atomic_write(path, existing + entry_block(entry) + "\n")


def day_entry_ts(content: str) -> set[int]:
    return {
        int(m)
        for m in re.findall(
            r"^" + re.escape(ENTRY_MARKER_PREFIX) + r"(\d+) -->",
            content,
            re.MULTILINE,
        )
    }


def day_tombstone_ts(content: str) -> set[int]:
    return {
        int(m)
        for m in re.findall(
            r"^" + re.escape(TOMBSTONE_MARKER_PREFIX) + r"(\d+) -->",
            content,
            re.MULTILINE,
        )
    }


def _split_day_blocks(content: str) -> tuple[str, list[tuple[int, str]]]:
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


def apply_delta(entries: list[dict], tombstones: list[dict]) -> None:
    """补齐缺失条目并按 tombstone 移除本地已删条目，保持当天文件按 `ts` 时间有序。

    作用范围仅限“今天”（UTC+8）：`date != 今天` 的条目/墓碑直接忽略（历史日以整文件覆盖）。
    同 `ts` 云端内容与本地不同时以云端块替换；本地已是墓碑时绝不被条目复活。
    """
    entry_by_date: dict[str, list[dict]] = {}
    for entry in entries:
        entry_by_date.setdefault(entry["date"], []).append(entry)
    tomb_by_date: dict[str, list[dict]] = {}
    for tombstone in tombstones:
        tomb_by_date.setdefault(tombstone.get("date", ""), []).append(tombstone)

    today = today_utc8()
    with file_lock(records_dir() / ".journal.lock"):
        for date in sorted(set(entry_by_date) | set(tomb_by_date)):
            if date != today:
                continue
            if not _valid_iso_date(date):
                logger.warning("entry_date_invalid skips date=%r", date)
                continue
            ensure_day_file(date)
            path = day_path(date)
            content = path.read_text(encoding="utf-8")
            existing_tombs = day_tombstone_ts(content)
            header, blocks = _split_day_blocks(content)

            for entry in entry_by_date.get(date, []):
                ts = int(entry["ts"])
                if ts in existing_tombs:
                    continue
                server_block = entry_block(entry) + "\n"
                local_blocks = [
                    b
                    for b in blocks
                    if b[0] == ts and b[1].lstrip().startswith(ENTRY_MARKER_PREFIX)
                ]
                if local_blocks and all(b[1] == server_block for b in local_blocks):
                    continue
                blocks = [b for b in blocks if b[0] != ts]
                blocks.append((ts, server_block))

            removed_trash: list[str] = []
            for tombstone in tomb_by_date.get(date, []):
                ts = int(tombstone["ts"])
                if ts in existing_tombs:
                    continue
                removed_trash.extend(
                    b[1]
                    for b in blocks
                    if b[0] == ts and b[1].lstrip().startswith(ENTRY_MARKER_PREFIX)
                )
                blocks = [b for b in blocks if b[0] != ts]
                blocks.append((ts, tombstone_block(ts) + "\n"))
                existing_tombs.add(ts)

            blocks.sort(key=lambda item: item[0])
            rebuilt = header + "".join(b[1] for b in blocks)
            if rebuilt != content:
                atomic_write(path, rebuilt)
            _append_trash_blocks(removed_trash)


# ---------- 本地解析 / 离线删除 / 单文件垃圾桶 ----------


def _parse_entry_block(block: str, date: str) -> dict | None:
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


def day_entries(date: str) -> list[dict]:
    """解析某天文件里当前有效的条目（不含墓碑），按文件出现顺序返回。"""
    path = day_path(date)
    if not path.exists():
        return []
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return []
    _, blocks = _split_day_blocks(content)
    result = []
    for _ts, block_text in blocks:
        parsed = _parse_entry_block(block_text, date)
        if parsed is not None:
            result.append(parsed)
    return result


def latest_local_entry(date: str) -> dict | None:
    """返回本地某天时间戳最大的一条有效条目（供离线删除本地最新一条）。"""
    entries = day_entries(date)
    if not entries:
        return None
    return max(entries, key=lambda e: e["ts"])


def _read_trash_by_ts(date: str) -> dict[int, dict]:
    """解析本地单文件垃圾桶 ``Records/trash.md``，返回 ``{ts: entry_dict}``。"""
    path = trash_path()
    if not path.exists():
        return {}
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {}
    result: dict[int, dict] = {}
    _, blocks = _split_day_blocks(content)
    for _ts, block_text in blocks:
        if not block_text.lstrip().startswith(ENTRY_MARKER_PREFIX):
            continue
        parsed = _parse_entry_block(block_text, date)
        if parsed is not None:
            result[parsed["ts"]] = parsed
    return result


def today_local_state(date: str | None = None) -> tuple[list[dict], list[dict]]:
    """读取本地某天（默认今天）的完整状态 ``(entries, deletes)``，供整日 CRDT 状态同步。

    ``Records/<今天>.md`` 与 ``Records/trash.md`` 是全部本地状态的唯一来源。
    """
    target_date = date or today_utc8()
    with file_lock(records_dir() / ".journal.lock"):
        path = day_path(target_date)
        if not path.exists():
            return [], []
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return [], []
        _, blocks = _split_day_blocks(content)
        entries: list[dict] = []
        tombstone_ts: list[int] = []
        for ts, block_text in blocks:
            parsed = _parse_entry_block(block_text, target_date)
            if parsed is not None:
                entries.append(parsed)
            elif block_text.lstrip().startswith(TOMBSTONE_MARKER_PREFIX):
                tombstone_ts.append(ts)
        deletes: list[dict] = []
        if tombstone_ts:
            trash_by_ts = _read_trash_by_ts(target_date)
            for ts in tombstone_ts:
                deletes.append(
                    {
                        "ts": ts,
                        "date": target_date,
                        "entry": trash_by_ts.get(ts),
                    }
                )
        return entries, deletes


def _append_trash_blocks(blocks: list[str]) -> None:
    """把若干条目块并入单文件垃圾桶 ``Records/trash.md``（按 `ts` 排序并去重）。"""
    cleaned: list[tuple[int, str]] = []
    for block in blocks:
        match = re.match(r"\s*<!-- myrecord-time:(\d+) -->", block)
        if not match:
            continue
        cleaned.append((int(match.group(1)), block.strip("\n")))
    if not cleaned:
        return
    path = trash_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[int, str] = {}
    if path.exists():
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            content = ""
        _, parsed_blocks = _split_day_blocks(content)
        for ts, block_text in parsed_blocks:
            stripped = block_text.strip("\n")
            if stripped.startswith(ENTRY_MARKER_PREFIX):
                existing.setdefault(ts, stripped)
    for ts, block_text in cleaned:
        existing.setdefault(ts, block_text)
    atomic_write(
        path,
        "".join(block + "\n" for _ts, block in sorted(existing.items())),
    )


def delete_record(entry: dict) -> bool:
    """离线删除本地某条：移除条目块、原位写墓碑、正文并入本地垃圾桶；返回是否真删除。

    仅允许删“今天”。删除后由上层通知后台线程通过 ``sync_today`` 与服务端幂等合并。
    """
    date = entry.get("date", "")
    if date != today_utc8():
        return False
    ts = int(entry["ts"])
    with file_lock(records_dir() / ".journal.lock"):
        path = day_path(date)
        if not path.exists():
            return False
        content = path.read_text(encoding="utf-8")
        if ts not in day_entry_ts(content):
            return False
        header, blocks = _split_day_blocks(content)
        removed = [
            block_text
            for block_ts, block_text in blocks
            if block_ts == ts and block_text.lstrip().startswith(ENTRY_MARKER_PREFIX)
        ]
        blocks = [item for item in blocks if item[0] != ts]
        if ts not in day_tombstone_ts(content):
            blocks.append((ts, tombstone_block(ts) + "\n"))
        blocks.sort(key=lambda item: item[0])
        atomic_write(path, header + "".join(item[1] for item in blocks))
        _append_trash_blocks(removed)
    return True

"""服务端权威存储：`Records/` 的唯一写入者（整日 CRDT 状态合并 + 每日总结写入）。

- 无内存副本、无 `state.json`：每次读写均直接以磁盘上的 `Records/<今天>.md` 为唯一事实源；
- `sync_today(device_id, date, entries, deletes)` 在**单次跨进程 `.journal.lock`** 下完成
  整日集合并集（CRDT：**墓碑永远胜过条目**，同 id 保留文件已有内容，被删正文入 `trash.md`），
  只读盘一次、仅在有变更时原子写盘一次；
- `update_summary(date, summary_text, expected_content_hash=...)` 共用同一把 `.journal.lock`，
  由 AI 写入 `<summary>` 区域，确保同步写与 AI 写绝不并发冲突。
"""

import contextlib
import datetime
import hashlib
import logging
import re
from pathlib import Path

from . import render
from .atomic_write import atomic_write


logger = logging.getLogger(__name__)

# 展示/分组与“今天”统一时区：epoch 是无时区的绝对时间，固定按 UTC+8 换算（非配置项）。
_UTC8 = datetime.timezone(datetime.timedelta(hours=8))


def today_utc8() -> str:
    """当前 UTC+8 自然日 YYYY-MM-DD（固定时区，非配置项）。"""
    return datetime.datetime.now(tz=_UTC8).date().isoformat()


def _as_int(value: object, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def derive_date(ts: int) -> str:
    """由毫秒时间戳推导日期（UTC+8），仅作为缺少 date 字段时的兜底。"""
    if ts <= 0:
        return today_utc8()
    return datetime.datetime.fromtimestamp(ts / 1000.0, tz=_UTC8).date().isoformat()


def _normalized_date(value: object, ts: int) -> str:
    if isinstance(value, str):
        try:
            return datetime.date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return derive_date(ts)


class Store:
    def __init__(self, records_dir: Path):
        self.records_dir = Path(records_dir)

    # ---------- 文件读写与统一跨进程锁 ----------

    def _day_path(self, date: str) -> Path:
        return self.records_dir / f"{date}.md"

    def _read_day(self, date: str) -> str:
        try:
            return self._day_path(date).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return ""

    @contextlib.contextmanager
    def _journal_locked(self):
        """跨进程互斥（所有 SSH stdio 会话与后台 AI 写 `<summary>` 共用同一把锁）。"""
        from ..ai.file_lock import FileLock

        self.records_dir.mkdir(parents=True, exist_ok=True)
        lock = FileLock.acquire(self.records_dir / ".journal.lock", blocking=True)
        if lock is None:
            raise RuntimeError("日记文件锁获取失败")
        try:
            yield
        finally:
            lock.release()

    def _read_blocks(self, today: str) -> tuple[str, list[tuple[int, str, str]]]:
        content = self._read_day(today)
        if content.strip():
            return render.split_day_blocks(content, today)
        return render.day_header(today), []

    @staticmethod
    def _write_blocks(path: Path, header: str, blocks: list[tuple[int, str, str]]) -> None:
        ordered = sorted(blocks, key=lambda item: (item[0], item[1]))
        atomic_write(path, header + "".join(block[2] for block in ordered))

    def _append_trash(self, bodies: list[dict]) -> None:
        """把若干被删正文并入单文件垃圾桶 ``Records/trash.md``（按时间戳排序、按 id 去重）。"""
        path = self.records_dir / "trash.md"
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            content = ""
        _header, blocks = render.split_day_blocks(content, "")
        existing = []
        for _ts, block_id, block_text in blocks:
            if not render.is_entry_block(block_text):
                continue
            key = int(block_id) if block_id.isdigit() else 0
            existing.append((key, block_id, block_text.strip("\n")))
        ids = {block_id for _key, block_id, _text in existing}
        for body in bodies:
            entry_id = body.get("entry_id")
            if not entry_id or entry_id in ids:
                continue
            key = int(entry_id) if str(entry_id).isdigit() else 0
            existing.append((key, entry_id, render.entry_block(body).strip("\n")))
            ids.add(entry_id)
        existing.sort(key=lambda item: (item[0], item[1]))
        self.records_dir.mkdir(parents=True, exist_ok=True)
        atomic_write(path, "".join(text + "\n" for _key, _block_id, text in existing))

    def _warn_if_conflict(self, entry_id: str, entry: dict, blocks: list, today: str) -> None:
        for _ts, block_id, block_text in blocks:
            if block_id != entry_id or not render.is_entry_block(block_text):
                continue
            existing = render.parse_entry_block(block_text, today)
            if existing is None:
                return
            if existing.get("text") != (entry.get("text") or "").strip() or existing.get(
                "tag"
            ) != (entry.get("tag") or "").strip():
                logger.warning("entry_id_conflict entry_id=%s action=keep_file", entry_id)
            return

    @staticmethod
    def _state_from_blocks(blocks: list[tuple[int, str, str]], today: str) -> dict:
        entries: list[dict] = []
        tombstones: list[dict] = []
        for sort_ts, entry_id, block_text in blocks:
            parsed = render.parse_entry_block(block_text, today)
            if parsed is not None:
                entries.append(parsed)
            else:
                tombstones.append({"entry_id": entry_id, "date": today, "entry_ts": sort_ts})
        entries.sort(key=lambda e: (_as_int(e.get("ts")), e["entry_id"]))
        tombstones.sort(key=lambda t: (_as_int(t.get("entry_ts")), t["entry_id"]))
        return {"entries": entries, "tombstones": tombstones}

    # ---------- 唯一整日 CRDT 状态同步 ----------

    def sync_today(
        self,
        device_id: str,
        *,
        date: str | None = None,
        entries: list[dict] | None = None,
        deletes: list[dict] | None = None,
    ) -> tuple[dict, bool]:
        """单次锁内完成“今天”的 CRDT 集合合并，返回 ``(authoritative_state, expired)``。

        - 若 ``date`` 或任一条目/删除归属非今天（UTC+8），直接拒绝（``expired=True``），不做写入；
        - 合并语义：**tombstone 永远胜过 entry**，同 id 保留云端已有正文；
        - 仅在磁盘内容确实变化时原子写盘，幂等重推零磁盘 I/O。
        """
        today = today_utc8()
        if date and date != today:
            return {"entries": [], "tombstones": []}, True

        incoming_entries = [e for e in (entries or []) if isinstance(e, dict) and e.get("entry_id")]
        incoming_deletes = [d for d in (deletes or []) if isinstance(d, dict) and d.get("entry_id")]

        for entry in incoming_entries:
            if _normalized_date(entry.get("date"), _as_int(entry.get("ts"))) != today:
                return {"entries": [], "tombstones": []}, True
        for item in incoming_deletes:
            body = item.get("entry") if isinstance(item.get("entry"), dict) else {}
            d_date = _normalized_date(item.get("date") or body.get("date"), _as_int(body.get("ts")))
            if d_date != today:
                return {"entries": [], "tombstones": []}, True

        with self._journal_locked():
            header, blocks = self._read_blocks(today)
            entry_ids = {bid for _ts, bid, text in blocks if render.is_entry_block(text)}
            tomb_ids = {bid for _ts, bid, text in blocks if not render.is_entry_block(text)}
            incoming_delete_ids = {str(d["entry_id"]) for d in incoming_deletes}
            changed = False
            trash_bodies: list[dict] = []

            # 1) 先并入新增条目（已在云端或本次即将删除的 id 不再写回，确保墓碑永远胜出）
            for entry in incoming_entries:
                entry_id = str(entry["entry_id"])
                if entry_id in tomb_ids or entry_id in incoming_delete_ids:
                    continue
                if entry_id in entry_ids:
                    self._warn_if_conflict(entry_id, entry, blocks, today)
                    continue
                record = {
                    "entry_id": entry_id,
                    "device_id": str(entry.get("device_id") or device_id).strip(),
                    "date": today,
                    "ts": _as_int(entry.get("ts")),
                    "tag": entry.get("tag", ""),
                    "text": entry.get("text", ""),
                }
                blocks.append((record["ts"], entry_id, render.entry_block(record) + "\n"))
                entry_ids.add(entry_id)
                changed = True

            # 2) 再并入删除（写墓碑 + 被删正文入垃圾桶）
            for item in incoming_deletes:
                entry_id = str(item["entry_id"])
                if entry_id in tomb_ids:
                    continue
                entry_blocks = [
                    (ts, text)
                    for ts, bid, text in blocks
                    if bid == entry_id and render.is_entry_block(text)
                ]
                parsed = (
                    render.parse_entry_block(entry_blocks[0][1], today)
                    if entry_blocks
                    else None
                )
                fallback_body = item.get("entry") if isinstance(item.get("entry"), dict) else None
                body = parsed or fallback_body
                blocks = [
                    b for b in blocks if not (b[1] == entry_id and render.is_entry_block(b[2]))
                ]
                sort_ts = _as_int((body or {}).get("ts")) or (
                    entry_blocks[0][0] if entry_blocks else 0
                )
                blocks.append((sort_ts, entry_id, render.tombstone_block(entry_id) + "\n"))
                tomb_ids.add(entry_id)
                changed = True
                if body is not None:
                    trash_bodies.append(body)

            if changed:
                self._write_blocks(self._day_path(today), header, blocks)
                if trash_bodies:
                    self._append_trash(trash_bodies)

            return self._state_from_blocks(blocks, today), False

    # ---------- 每日总结写入（由 AI 调用，共用同一把 .journal.lock） ----------

    def update_summary(
        self,
        date: str,
        summary_text: str,
        *,
        expected_content_hash: str | None = None,
    ) -> str:
        """安全地把每日总结写入某日日记顶部的 `<summary>` 区域。"""
        file_path = self._day_path(date)
        with self._journal_locked():
            if not file_path.exists():
                return f"找不到 {date} 的记录。"
            content = file_path.read_text(encoding="utf-8")
            if expected_content_hash is not None:
                actual_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
                if actual_hash != expected_content_hash:
                    return f"{date} 的记录在总结生成期间发生变化，未写入过时总结。"
            if not re.search(r"<summary>.*?</summary>", content, re.DOTALL):
                return f"{date} 的记录缺少 <summary> 区域。"
            new_content = re.sub(
                r"<summary>.*?</summary>",
                lambda _match: f"<summary>\n{summary_text}\n</summary>",
                content,
                count=1,
                flags=re.DOTALL,
            )
            atomic_write(file_path, new_content)
            return f"{date} 的总结已写入文档顶部。"

    # ---------- 只读查询 ----------

    def today_state(self) -> dict:
        today = today_utc8()
        content = self._read_day(today)
        _header, entries, tombstones = render.parse_day(content, today)
        entries.sort(key=lambda e: (_as_int(e.get("ts")), e["entry_id"]))
        tombstones.sort(key=lambda t: (_as_int(t.get("entry_ts")), t["entry_id"]))
        return {"entries": entries, "tombstones": tombstones}

    def today_file_counts(self) -> tuple[int, int]:
        content = self._read_day(today_utc8())
        entry_re = re.compile(
            r"^" + re.escape(render.ENTRY_MARKER_PREFIX) + r"[^>]+ -->",
            re.MULTILINE,
        )
        tomb_re = re.compile(
            r"^" + re.escape(render.TOMBSTONE_MARKER_PREFIX) + r"[^>]+ -->",
            re.MULTILINE,
        )
        return len(entry_re.findall(content)), len(tomb_re.findall(content))

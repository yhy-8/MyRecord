"""服务端权威存储：**「今天」的 ``Records/<今天>.md`` 文件即唯一事实源**。

- 无内存副本、无 ``state.json``：每次读取直接解析磁盘上的 ``Records/<今天>.md``，
  每次写入（新增 / 删除）都在跨进程 ``.journal.lock`` 下「读文件 → 按 entry_id 合并 →
  原子写回」，多进程并发或更新部署、重启都不会丢失当天记录。
- ``Records/trash.md``：单文件垃圾桶（全部已删正文），同样以文件为准。
- 变更令牌：``sha256(今天文件内容)``；``pull`` 始终返回今天全量，客户端按 ``entry_id``
  幂等合并。
- 同一 ``entry_id`` 已存在时，**以文件现有内容为准**：视为已处理（客户端可清 outbox），
  不替换、不复活，并记一条 ``entry_id_conflict`` 日志。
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


def _normalized_date(value: object, ts: int) -> str:
    """把 entry 的 date 规范为合法的 YYYY-MM-DD；非法时回退到由 ts 推导。"""
    if isinstance(value, str):
        try:
            return datetime.date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return derive_date(ts)


def derive_date(ts: int) -> str:
    """由毫秒时间戳推导日期（UTC+8），仅作为缺少 date 字段时的兜底。"""
    if ts <= 0:
        return today_utc8()
    return (
        datetime.datetime.fromtimestamp(ts / 1000.0, tz=_UTC8).date().isoformat()
    )


class Store:
    def __init__(self, records_dir: Path):
        self.records_dir = Path(records_dir)

    # ---------- 今天文件读写 ----------

    def _today_path(self) -> Path:
        return self.records_dir / f"{today_utc8()}.md"

    def _read_today(self) -> str:
        try:
            return self._today_path().read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return ""

    @contextlib.contextmanager
    def _journal_locked(self):
        """跨进程互斥（与 AI 写 <summary>、多个 SSH stdio 会话共用同一把锁约定）。"""
        from ..ai.file_lock import FileLock

        self.records_dir.mkdir(parents=True, exist_ok=True)
        lock = FileLock.acquire(self.records_dir / ".journal.lock", blocking=True)
        try:
            yield
        finally:
            if lock is not None:
                lock.release()

    def _read_blocks(self, today: str) -> tuple[str, list[tuple[int, str, str]]]:
        content = self._read_today()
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

    # ---------- 写操作（仅今天，立即原子落盘） ----------

    def append_entries(self, device_id: str, entries: list[dict]) -> tuple[list[str], list[str]]:
        """按 entry_id 合并多个条目（**仅今天**），返回 ``(accepted, rejected)``。"""
        today = today_utc8()
        added: list[str] = []
        superseded: list[str] = []
        rejected: list[str] = []
        for entry in entries:
            entry_id = entry.get("entry_id")
            if not entry_id:
                continue
            date = _normalized_date(entry.get("date"), _as_int(entry.get("ts")))
            if date != today:
                rejected.append(entry_id)
        if rejected:
            return [], rejected

        with self._journal_locked():
            _header, blocks = self._read_blocks(today)
            entry_ids = {
                block_id for _ts, block_id, text in blocks if render.is_entry_block(text)
            }
            tomb_ids = {
                block_id for _ts, block_id, text in blocks if not render.is_entry_block(text)
            }
            for entry in entries:
                entry_id = entry.get("entry_id")
                if not entry_id:
                    continue
                if entry_id in tomb_ids:
                    superseded.append(entry_id)
                    continue
                if entry_id in entry_ids:
                    self._warn_if_conflict(entry_id, entry, blocks, today)
                    superseded.append(entry_id)
                    continue
                record = {
                    "entry_id": entry_id,
                    "device_id": device_id,
                    "date": today,
                    "ts": _as_int(entry.get("ts")),
                    "tag": entry.get("tag", ""),
                    "text": entry.get("text", ""),
                }
                blocks.append((record["ts"], entry_id, render.entry_block(record) + "\n"))
                entry_ids.add(entry_id)
                added.append(entry_id)
            if added:
                self._write_blocks(self._today_path(), _header, blocks)
        return added + superseded, rejected

    def _warn_if_conflict(self, entry_id, entry, blocks, today) -> None:
        """同 id 已存在：若正文/标签不同，记一条冲突日志（不改文件，文件现有内容为准）。"""
        for _ts, block_id, block_text in blocks:
            if block_id != entry_id or not render.is_entry_block(block_text):
                continue
            existing = render.parse_entry_block(block_text, today)
            if existing is None:
                return
            if existing.get("text") != (entry.get("text") or "").strip() or existing.get(
                "tag"
            ) != (entry.get("tag") or "").strip():
                logger.warning(
                    "entry_id_conflict entry_id=%s action=keep_file", entry_id
                )
            return

    def apply_deletes(
        self, device_id: str, deletes: list[dict]
    ) -> tuple[list[str], list[str]]:
        """批量应用客户端删除（tombstone 以 entry_id 为准，**仅今天**），返回 ``(accepted, rejected)``。

        每个 delete 形如 ``{entry_id, date, entry}``：``entry`` 是被删正文（离线新建后即删、
        云端从未有过时据此把正文放进垃圾桶，并写入墓碑防别端重推复活）。
        """
        today = today_utc8()
        accepted: list[str] = []
        rejected: list[str] = []
        for item in deletes:
            entry_id = item.get("entry_id")
            if not entry_id:
                continue
            body = item.get("entry") or {}
            date = _normalized_date(
                item.get("date") or body.get("date"), _as_int(body.get("ts"))
            )
            if date != today:
                rejected.append(entry_id)
        if rejected:
            return [], rejected

        with self._journal_locked():
            _header, blocks = self._read_blocks(today)
            tomb_ids = {
                block_id for _ts, block_id, text in blocks if not render.is_entry_block(text)
            }
            trash_bodies: list[dict] = []
            for item in deletes:
                entry_id = item.get("entry_id")
                if not entry_id:
                    continue
                if entry_id in tomb_ids:
                    accepted.append(entry_id)
                    continue
                entry_blocks = [
                    (ts, text)
                    for ts, block_id, text in blocks
                    if block_id == entry_id and render.is_entry_block(text)
                ]
                parsed = (
                    render.parse_entry_block(entry_blocks[0][1], today)
                    if entry_blocks
                    else None
                )
                body = parsed or item.get("entry")
                blocks = [
                    block
                    for block in blocks
                    if not (
                        block[1] == entry_id and render.is_entry_block(block[2])
                    )
                ]
                sort_ts = _as_int((body or {}).get("ts")) or (
                    entry_blocks[0][0] if entry_blocks else 0
                )
                blocks.append(
                    (sort_ts, entry_id, render.tombstone_block(entry_id) + "\n")
                )
                tomb_ids.add(entry_id)
                if body is not None:
                    trash_bodies.append(body)
                accepted.append(entry_id)
            if accepted:
                self._write_blocks(self._today_path(), _header, blocks)
                if trash_bodies:
                    self._append_trash(trash_bodies)
        return accepted, rejected

    # ---------- 读操作（直接以磁盘文件为准） ----------

    def today_state(self) -> dict:
        """当前「今天」的权威全量：直接解析磁盘今天文件，返回条目、墓碑与 sha256 令牌。"""
        today = today_utc8()
        content = self._read_today()
        _header, entries, tombstones = render.parse_day(content, today)
        token = hashlib.sha256(content.encode("utf-8")).hexdigest()
        entries.sort(key=lambda e: (_as_int(e.get("ts")), e["entry_id"]))
        tombstones.sort(key=lambda t: (_as_int(t.get("entry_ts")), t["entry_id"]))
        return {"token": token, "entries": entries, "tombstones": tombstones}

    def pull(self, after_token: str = "") -> dict:
        """返回「今天」的全量条目与墓碑（客户端按 entry_id 幂等合并）。"""
        return self.today_state()

    def today_file_counts(self) -> tuple[int, int]:
        """从「今天」的 Records 文件解析条目数与墓碑数（计数以文件为准）。"""
        content = self._read_today()
        entry_re = re.compile(
            r"^" + re.escape(render.ENTRY_MARKER_PREFIX) + r"[^>]+ -->",
            re.MULTILINE,
        )
        tomb_re = re.compile(
            r"^" + re.escape(render.TOMBSTONE_MARKER_PREFIX) + r"[^>]+ -->",
            re.MULTILINE,
        )
        return len(entry_re.findall(content)), len(tomb_re.findall(content))

    def snapshot(self) -> dict:
        state = self.today_state()
        return {
            "token": state["token"],
            "entries": {e["entry_id"]: e for e in state["entries"]},
            "tombstones": {t["entry_id"]: t for t in state["tombstones"]},
        }

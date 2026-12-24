"""数据空间定期备份：纯 Python 标准库 tarfile 内置实现，零外部 shell 依赖。

服务端运行期间，后台调度每隔 60 秒检查一次是否已达备份周期（默认 7 天），
到期则把整个 data 目录原子打成单个 gzip tar 快照并保留最近 N 份（默认 7 份）。
上次成功备份时间持久化在 data 目录 ``.backup-state.json``；服务端停止期间错过的
备份会在下次启动后立即补跑（等效于 systemd timer 的 ``Persistent=true``）。
也可通过 ``backup`` 子命令随时手动触发。
"""

import datetime
import json
import logging
import os
import tarfile
from pathlib import Path

from .. import config as server_config
from ..ai.file_lock import FileLock
from .atomic_write import atomic_write

logger = logging.getLogger(__name__)

BACKUP_INTERVAL_DAYS = 7
DEFAULT_KEEP = 7
_BACKUP_STATE_FILE = ".backup-state.json"
_BACKUP_LOCK_FILE = ".backup.lock"
_ARCHIVE_PREFIX = "MyRecord-data-"
_ARCHIVE_SUFFIX = ".tar.gz"


def default_backup_dir() -> Path:
    """默认备份目录：<服务运行根目录>/backups。"""
    return server_config.server_home() / "backups"


def _state_path(data_dir: Path) -> Path:
    return data_dir / _BACKUP_STATE_FILE


def _load_state(data_dir: Path) -> dict:
    path = _state_path(data_dir)
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}


def _save_state(data_dir: Path, state: dict) -> None:
    atomic_write(_state_path(data_dir), json.dumps(state, ensure_ascii=False, indent=2))


def _backup_due(state: dict, now: datetime.datetime) -> bool:
    last = state.get("last_backup_at", "")
    if not last:
        return True
    try:
        return now >= datetime.datetime.fromisoformat(last) + datetime.timedelta(
            days=BACKUP_INTERVAL_DAYS
        )
    except ValueError:
        return True


def _next_archive_path(target_dir: Path, now: datetime.datetime) -> Path:
    stamp = now.strftime("%Y%m%d-%H%M%S")
    base = target_dir / f"{_ARCHIVE_PREFIX}{stamp}{_ARCHIVE_SUFFIX}"
    if not base.exists():
        return base
    seq = 1
    while True:
        candidate = target_dir / f"{_ARCHIVE_PREFIX}{stamp}-{seq}{_ARCHIVE_SUFFIX}"
        if not candidate.exists():
            return candidate
        seq += 1


def _prune_old_backups(target_dir: Path, keep: int) -> None:
    archives = [
        p
        for p in target_dir.glob(f"{_ARCHIVE_PREFIX}*{_ARCHIVE_SUFFIX}")
        if p.is_file()
    ]
    archives.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    for stale in archives[keep:]:
        try:
            stale.unlink()
        except OSError:
            pass


def create_backup(
    data_dir: Path,
    backup_dir: Path | None = None,
    *,
    keep: int = DEFAULT_KEEP,
    now: datetime.datetime | None = None,
) -> Path:
    """把 data_dir 原子打包为 gzip tar 快照并只保留最近 keep 份。"""
    source = Path(data_dir).resolve()
    if not source.is_dir():
        raise FileNotFoundError(f"数据目录不存在: {source}")
    target_dir = (
        Path(backup_dir).resolve()
        if backup_dir is not None
        else default_backup_dir().resolve()
    )
    retain = max(1, int(keep))
    target_dir.mkdir(parents=True, exist_ok=True)

    out = _next_archive_path(target_dir, now or datetime.datetime.now())
    tmp_out = target_dir / f".{out.name}.{os.getpid()}.tmp"

    # 若备份目录恰巧位于数据目录内部，打包时跳过它避免递归自包含。
    nested_rel: str | None = None
    if target_dir.is_relative_to(source) and target_dir != source:
        nested_rel = (Path(source.name) / target_dir.relative_to(source)).as_posix()

    def _filter(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        if nested_rel and (
            info.name == nested_rel or info.name.startswith(nested_rel + "/")
        ):
            return None
        return info

    try:
        with tarfile.open(tmp_out, "w:gz") as tar:
            tar.add(source, arcname=source.name, filter=_filter)
        os.replace(tmp_out, out)
    except Exception:
        try:
            tmp_out.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    _prune_old_backups(target_dir, retain)
    return out


def run_backup_if_due(
    data_dir: Path,
    backup_dir: Path | None = None,
    *,
    keep: int = DEFAULT_KEEP,
) -> None:
    """若距上次成功备份已达 7 天（或从未备份）则执行一次备份，并记录时间。"""
    lock = FileLock.acquire(data_dir / _BACKUP_LOCK_FILE)
    if lock is None:
        return
    try:
        state = _load_state(data_dir)
        now = datetime.datetime.now()
        if not _backup_due(state, now):
            return
        try:
            archive = create_backup(data_dir, backup_dir, keep=keep, now=now)
        except Exception as error:
            detail = str(error).strip() or error.__class__.__name__
            state["last_error"] = detail
            _save_state(data_dir, state)
            logger.warning("backup_failed error=%s", detail)
            return
        state["last_backup_at"] = now.isoformat(timespec="seconds")
        state.pop("last_error", None)
        _save_state(data_dir, state)
        logger.info("backup_completed archive=%s", archive.name)
    except Exception as error:
        logger.warning("backup_cycle_failed error_type=%s", error.__class__.__name__)
    finally:
        lock.release()

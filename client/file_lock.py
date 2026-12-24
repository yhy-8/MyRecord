"""客户端文件互斥锁：进程内线程锁（全平台生效）+ POSIX 跨进程 flock。

客户端主输入线程与后台同步线程在同一进程内并发访问 `outbox.json`、`state.json`
与 `Records/<今天>.md`。按规范路径维护进程内 `threading.RLock`，确保 Windows 与
POSIX 均不存在多线程读写竞态；在 POSIX 平台额外叠加 `fcntl.flock` 保护多实例。
"""

import contextlib
import threading
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}


def _thread_lock_for(path: Path) -> threading.RLock:
    key = path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def file_lock(path):
    """阻塞式获取给定路径的排他锁（线程级 + POSIX 进程级），退出时释放。"""
    path = Path(path)
    with _thread_lock_for(path):
        if fcntl is None:
            yield
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

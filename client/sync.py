"""客户端同步：基于单条常驻 SSH stdio 管道（同步一问一答 JSON-Lines）的自动对账与离线队列。

同步模型：
- 客户端只维护**一条常驻 SSH 子进程**，按同步“一问一答”收发 JSON-Lines（无异步多路复用、
  无服务端推送事件线程，兼容 Windows / Linux / macOS / Termux）。
- 认证与加密完全交给 OpenSSH：支持 ``mode: "config"``（复用本地 ``~/.ssh/config``）与
  ``mode: "direct"``（显式 host/port/user/identity，强制 ``-F none``）两种独立模式。
- 记录写入与离线 ``/d`` 删除只做本地立即落盘 + 非阻塞入队（``enqueue`` / ``enqueue_delete``），
  由唯一后台线程（``background_sync_loop``）负责离线重连完整对账与队列冲刷；在线空闲时零流量。
"""

import collections
import hashlib
import json
import logging
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path

from . import config, identity, journal
from .atomic_write import atomic_write
from .file_lock import file_lock


logger = logging.getLogger(__name__)

_DEFAULT_REQUEST_TIMEOUT = 30.0
_HANDSHAKE_TIMEOUT = 15.0
_MAX_BANNER_LINES = 64
_SAFE_TOKEN_RE = re.compile(r"^[^\s\x00-\x1f\x7f]+$")


class SyncError(RuntimeError):
    """同步失败（SSH 连接、认证、协议或超时）。"""


class ConfigError(SyncError):
    """客户端 SSH 配置缺失或不合法。"""


class _ConnectionBrokenError(SyncError):
    """内部标记：已有 SSH 管道意外断开/EOF（区别于超时或协议错误）。"""


def _state_path() -> Path:
    return config.config_path().parent / "state.json"


def _outbox_path() -> Path:
    return config.config_path().parent / "outbox.json"


def _read_state() -> str:
    """读取本地“已见到的变更令牌”（今天文件的 sha256）；缺失/损坏回退空串。"""
    path = _state_path()
    if not path.exists():
        return ""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ""
    token = value.get("token", "") if isinstance(value, dict) else ""
    return token if isinstance(token, str) else ""


def _save_state(token: str) -> None:
    atomic_write(_state_path(), json.dumps({"token": token}))


def _save_outbox(entries: list[dict], deletes: list[dict] | None = None) -> None:
    atomic_write(
        _outbox_path(),
        json.dumps({"entries": entries, "deletes": deletes or []}, ensure_ascii=False),
    )


def _load_outbox() -> list[dict]:
    path = _outbox_path()
    if not path.exists():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return list(value.get("entries", [])) if isinstance(value, dict) else []
    except (OSError, ValueError, TypeError):
        return []


def _load_deletes() -> list[dict]:
    """离线待推送的删除（tombstone + 被删正文）。"""
    path = _outbox_path()
    if not path.exists():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return list(value.get("deletes", [])) if isinstance(value, dict) else []
    except (OSError, ValueError, TypeError):
        return []


# ---------- SSH 命令构造与错误分类 ----------


def _validate_ssh_token(value: str, label: str, *, forbid_at: bool = False) -> str:
    text = str(value or "").strip()
    if not text:
        raise ConfigError(f"未填写 {label}")
    if text.startswith("-"):
        raise ConfigError(f"{label} 不能以 '-' 开头：{text}")
    if not _SAFE_TOKEN_RE.fullmatch(text):
        raise ConfigError(f"{label} 不能包含空白或控制字符：{text!r}")
    if forbid_at and "@" in text:
        raise ConfigError(f"{label} 不能包含 '@'：{text}")
    return text


def build_remote_command(remote_dir: str) -> str:
    """构造在远端执行的 POSIX sh 命令：定位服务端实际文件夹并启动 ``stdio`` 子命令。

    ``remote_dir`` 为服务器上实际的服务所在文件夹（包含 ``main.py``，默认名为 ``server``，
    支持重命名）；若指向其父目录（包含 ``server/main.py``）也兼容回退。
    """
    raw = str(remote_dir or "").strip()
    if not raw:
        raise ConfigError("未填写 ssh.remote_dir（请填服务器上实际的服务所在文件夹路径）")
    if any(ch in raw for ch in ("\n", "\r", "\x00")):
        raise ConfigError("ssh.remote_dir 不能包含换行或控制字符")
    if raw == "~":
        dir_expr = '"$HOME"'
    elif raw.startswith("~/"):
        dir_expr = '"$HOME"/' + shlex.quote(raw[2:])
    else:
        dir_expr = shlex.quote(raw)
    return (
        f"d={dir_expr}; "
        '[ ! -f "$d/main.py" ] && [ -f "$d/server/main.py" ] && d="$d/server"; '
        'd=$(cd -- "$d" && pwd) || exit 1; '
        'cd -- "$(dirname -- "$d")" || exit 1; '
        'pkg=$(basename -- "$d"); '
        'if [ -x "$d/.venv/bin/python" ]; then '
        'exec "$d/.venv/bin/python" -m "$pkg.main" stdio; '
        'else exec python3 -m "$pkg.main" stdio; fi'
    )


def build_ssh_command(ssh_cfg: dict) -> tuple[list[str], str, str]:
    """按客户端 SSH 配置生成 ``(argv, display_target, manual_ssh_hint)``。

    严格区分两种模式：
    - ``config``：复用本地 ``~/.ssh/config``，只使用 ``ssh.config.host``。
    - ``direct``：加 ``-F none`` 跳过 ``~/.ssh/config``，使用 ``ssh.direct`` 中的标准参数。
    """
    if not isinstance(ssh_cfg, dict):
        raise ConfigError("缺少 client.ssh 配置")
    mode = str(ssh_cfg.get("mode") or "config").strip().lower()
    remote_cmd = build_remote_command(str(ssh_cfg.get("remote_dir") or ""))

    base = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
    ]

    if mode == "config":
        cfg_section = ssh_cfg.get("config") or {}
        alias = _validate_ssh_token(cfg_section.get("host", ""), "ssh.config.host")
        argv = [*base, "--", alias, remote_cmd]
        return argv, f"ssh {alias}", f"ssh {alias}"

    if mode == "direct":
        direct = ssh_cfg.get("direct") or {}
        host = _validate_ssh_token(direct.get("host", ""), "ssh.direct.host")
        user_raw = str(direct.get("user") or "").strip()
        user = (
            _validate_ssh_token(user_raw, "ssh.direct.user", forbid_at=True)
            if user_raw
            else ""
        )
        port_raw = direct.get("port")
        port: int | None = None
        if port_raw is not None and str(port_raw).strip() != "":
            if isinstance(port_raw, bool):
                raise ConfigError("ssh.direct.port 必须是 1-65535 的整数")
            try:
                port = int(port_raw)
            except (TypeError, ValueError) as error:
                raise ConfigError("ssh.direct.port 必须是 1-65535 的整数") from error
            if not (1 <= port <= 65535):
                raise ConfigError("ssh.direct.port 必须在 1-65535 之间")

        identity_raw = str(direct.get("identity") or "").strip()
        if identity_raw and not Path(identity_raw).is_file():
            raise ConfigError(f"SSH 私钥文件不存在：{identity_raw}")

        argv = [*base, "-F", "none"]
        if port is not None:
            argv += ["-p", str(port)]
        if identity_raw:
            argv += ["-i", identity_raw, "-o", "IdentitiesOnly=yes"]
        target = f"{user}@{host}" if user else host
        argv += ["--", target, remote_cmd]
        display = f"{target}:{port}" if port is not None and port != 22 else target
        hint_parts = ["ssh", "-F", "none"]
        if port is not None and port != 22:
            hint_parts += ["-p", str(port)]
        if identity_raw:
            quoted_id = f'"{identity_raw}"' if any(c.isspace() for c in identity_raw) else identity_raw
            hint_parts += ["-i", quoted_id]
        hint_parts.append(target)
        return argv, display, " ".join(hint_parts)

    raise ConfigError(f"不支持的 SSH 模式：{mode}（仅支持 config 或 direct）")


def _classify_ssh_error(stderr: str, manual_hint: str) -> str:
    """把 SSH 原始 stderr 转成可读的中文排障提示。"""
    text = (stderr or "").strip()
    lower = text.lower()
    if "host key verification failed" in lower or "remote host identification has changed" in lower:
        hint = f"（可先在终端手动执行 `{manual_hint}` 确认主机指纹）" if manual_hint else ""
        return f"SSH 主机指纹未信任或已变更{hint}"
    if "permission denied" in lower:
        return "SSH 认证失败（Permission denied），请检查免密密钥、ssh-agent 或 ssh.direct.identity"
    if "could not resolve hostname" in lower or "name or service not known" in lower:
        return "无法解析主机名，请检查网络或 SSH 主机配置"
    if "connection refused" in lower:
        return "SSH 连接被拒绝，请检查服务器 SSH 服务与端口"
    if "connection timed out" in lower or "operation timed out" in lower or "timed out" in lower:
        return "SSH 连接超时，网络不可达"
    if "no module named" in lower:
        return "远端无法加载服务端模块，请检查 ssh.remote_dir 是否指向实际的服务所在文件夹"
    if "no such file or directory" in lower or "command not found" in lower or "not found" in lower:
        return "远端未找到服务目录或 Python，请检查 ssh.remote_dir 与服务端部署"
    for line in text.splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:160]
    return "SSH 连接已断开"


# ---------- 单连接同步一问一答 SSH 传输 ----------


class SSHTransport:
    """维护单条常驻 SSH 子进程，以单锁串行“写一行 JSON → 读一行 JSON”交互。"""

    def __init__(self, command_provider):
        """``command_provider`` 返回 ``(argv, display_target, manual_hint)``。"""
        self._command_provider = command_provider
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._stderr_lines: collections.deque[str] = collections.deque(maxlen=32)
        self._stderr_thread: threading.Thread | None = None
        self._next_id = 0
        self._manual_hint = ""

    @property
    def is_connected(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def _stderr_text(self) -> str:
        return "\n".join(self._stderr_lines)

    def _drain_stderr(self, stream) -> None:
        try:
            for line in stream:
                cleaned = line.rstrip("\r\n")
                if cleaned:
                    self._stderr_lines.append(cleaned)
        except (OSError, ValueError):
            pass

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def _readline(self, proc: subprocess.Popen, timeout: float) -> tuple[str, bool]:
        """跨平台带超时的单行读取（兼容 Windows 管道，不依赖 select）。"""
        timed_out = threading.Event()

        def on_timeout():
            timed_out.set()
            self._terminate_proc(proc)

        timer = threading.Timer(max(0.05, timeout), on_timeout)
        timer.daemon = True
        timer.start()
        try:
            assert proc.stdout is not None
            line = proc.stdout.readline()
        except (OSError, ValueError):
            line = ""
        finally:
            timer.cancel()
        return line, timed_out.is_set()

    def _close_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                self._terminate_proc(proc)
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=0.3)
            self._stderr_thread = None

    def _ensure_connected_locked(self, timeout: float = _HANDSHAKE_TIMEOUT) -> subprocess.Popen:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._close_locked()
        argv, _target, manual_hint = self._command_provider()
        self._manual_hint = manual_hint
        self._stderr_lines.clear()
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except FileNotFoundError as error:
            raise SyncError("本机未找到 ssh 命令，请先安装或启用 OpenSSH 客户端") from error
        except OSError as error:
            raise SyncError(f"无法启动 SSH 进程：{error}") from error

        self._proc = proc
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, args=(proc.stderr,), daemon=True
        )
        self._stderr_thread.start()

        # 等待服务端握手帧 `{"event": "ready"}`，忽略远端 shell 启动脚本可能输出的非 JSON 杂讯。
        deadline = time.monotonic() + timeout
        skipped = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._close_locked()
                detail = self._stderr_text().strip()
                raise SyncError(
                    _classify_ssh_error(detail, self._manual_hint)
                    if detail
                    else "SSH 握手超时（请检查网络、免密配置与 ssh.remote_dir）"
                )
            raw_line, timed_out = self._readline(proc, remaining)
            if timed_out:
                self._close_locked()
                detail = self._stderr_text().strip()
                raise SyncError(
                    _classify_ssh_error(detail, self._manual_hint)
                    if detail
                    else "SSH 握手超时（请检查网络、免密配置与 ssh.remote_dir）"
                )
            if not raw_line:
                self._close_locked()
                raise SyncError(_classify_ssh_error(self._stderr_text(), self._manual_hint))
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                skipped += 1
                if skipped > _MAX_BANNER_LINES:
                    self._close_locked()
                    raise SyncError("远端输出了过多非协议文本，无法建立同步会话")
                continue
            if isinstance(msg, dict) and msg.get("event") == "ready":
                return proc

    def ensure_connected(self, timeout: float = _HANDSHAKE_TIMEOUT) -> None:
        with self._lock:
            self._ensure_connected_locked(timeout=timeout)

    def _roundtrip_locked(
        self, proc: subprocess.Popen, req_id: int, line: str, timeout: float
    ) -> dict:
        assert proc.stdin is not None
        proc.stdin.write(line)
        proc.stdin.flush()
        raw_line, timed_out = self._readline(proc, timeout)
        if timed_out:
            self._close_locked()
            raise SyncError("服务端响应超时，SSH 连接已重置")
        if not raw_line:
            self._close_locked()
            raise _ConnectionBrokenError(
                _classify_ssh_error(self._stderr_text(), self._manual_hint)
            )
        try:
            resp = json.loads(raw_line)
        except ValueError as error:
            self._close_locked()
            raise SyncError("服务端返回了无效 JSON，SSH 连接已重置") from error
        if not isinstance(resp, dict) or resp.get("id") != req_id:
            self._close_locked()
            raise SyncError("服务端响应序号不匹配，SSH 连接已重置")
        return resp

    def request(
        self,
        op: str,
        payload: dict | None = None,
        *,
        device: str = "",
        timeout: float = _DEFAULT_REQUEST_TIMEOUT,
    ) -> dict:
        with self._lock:
            self._next_id += 1
            req_id = self._next_id
            msg = {"id": req_id, "op": op, "device": device}
            if payload:
                msg.update(payload)
            line = json.dumps(msg, ensure_ascii=False) + "\n"

            was_connected = self._proc is not None and self._proc.poll() is None
            proc = self._ensure_connected_locked()
            try:
                return self._roundtrip_locked(proc, req_id, line, timeout)
            except (BrokenPipeError, OSError, _ConnectionBrokenError):
                # 仅对复用旧连接时的管道断连/EOF 自动重建重试一次；超时与协议错误直接返回。
                if not was_connected:
                    self._close_locked()
                    raise
                self._close_locked()
                proc = self._ensure_connected_locked()
                try:
                    return self._roundtrip_locked(proc, req_id, line, timeout)
                except (BrokenPipeError, OSError) as error:
                    self._close_locked()
                    raise SyncError(f"SSH 通信失败：{error}") from error

    def close(self) -> None:
        with self._lock:
            self._close_locked()


# ---------- 同步客户端 ----------


class SyncClient:
    def __init__(self, *, command_provider=None, transport: SSHTransport | None = None):
        """构造同步客户端。

        默认按 ``client/config.yaml`` 的 ``client.ssh`` 组装本机 ``ssh`` 命令；
        测试可传入自定义 ``command_provider``。
        """
        self._command_provider = command_provider or self._default_command_provider
        self._transport = transport or SSHTransport(self._command_provider)
        # 入队信号：输入线程 enqueue / enqueue_delete 后唤醒后台线程，输入线程绝不做网络 I/O。
        self._outbox_event = threading.Event()
        # 串行化 full_sync 与 send_pending，避免并发重复冲刷。
        self._sync_lock = threading.Lock()

    @staticmethod
    def _default_command_provider() -> tuple[list[str], str, str]:
        ssh_cfg = config.load()["client"].get("ssh") or {}
        return build_ssh_command(ssh_cfg)

    @property
    def is_connected(self) -> bool:
        return self._transport.is_connected

    @property
    def target_label(self) -> str:
        try:
            _argv, display, _hint = self._command_provider()
            return display
        except SyncError:
            return "未配置"

    def close(self) -> None:
        self._transport.close()

    # ---------- 底层 RPC ----------

    def _call(
        self,
        op: str,
        payload: dict | None = None,
        *,
        timeout: float = _DEFAULT_REQUEST_TIMEOUT,
    ) -> dict:
        resp = self._transport.request(
            op, payload, device=identity.device_name(), timeout=timeout
        )
        if not resp.get("ok"):
            code = resp.get("code")
            err = resp.get("error") or (f"服务端返回 {code}" if code else "请求失败")
            raise SyncError(str(err))
        return resp.get("data") if isinstance(resp.get("data"), dict) else {}

    def _call_raw(
        self,
        op: str,
        payload: dict | None = None,
        *,
        timeout: float = _DEFAULT_REQUEST_TIMEOUT,
    ) -> dict:
        """返回完整响应帧（供 push 处理 422 过期拒绝）。"""
        return self._transport.request(
            op, payload, device=identity.device_name(), timeout=timeout
        )

    # ---------- 连接探测 ----------

    def probe(self) -> dict:
        """探测 SSH 配置与连通性，返回 ``{connected, configured, target, error}``。"""
        try:
            _argv, display, _hint = self._command_provider()
        except ConfigError as error:
            return {
                "connected": False,
                "configured": False,
                "target": "",
                "error": str(error),
            }
        try:
            self._call("ping", timeout=_HANDSHAKE_TIMEOUT)
            return {
                "connected": True,
                "configured": True,
                "target": display,
                "error": "",
            }
        except SyncError as error:
            return {
                "connected": False,
                "configured": True,
                "target": display,
                "error": str(error),
            }

    # ---------- 对账应用 ----------

    def _apply_delta(self, delta: dict) -> None:
        entries = delta.get("entries", []) or []
        tombstones = delta.get("tombstones", []) or []
        with file_lock(_state_path()):
            journal.apply_delta(entries, tombstones)
            _save_state(str(delta.get("token", _read_state())))

    # ---------- push / 离线队列（含离线删除） ----------

    def _store_in_outbox(self, entry: dict) -> None:
        """把条目写入离线队列（本地、快速，不做任何网络 I/O）。"""
        with file_lock(_outbox_path()):
            outbox = _load_outbox()
            deletes = _load_deletes()
            if entry.get("date") == journal.today_utc8():
                if not any(e.get("entry_id") == entry["entry_id"] for e in outbox):
                    outbox.append(entry)
            else:
                logger.warning(
                    "push_new_expired skip entry_id=%s date=%s",
                    entry.get("entry_id"),
                    entry.get("date"),
                )
            _save_outbox(outbox, deletes)

    def _store_delete_in_outbox(self, delete: dict) -> None:
        """把一条离线删除（墓碑 + 被删正文）写入离线队列（仅今天，不做网络 I/O）。

        若该条仍滞留在本地待推 ``entries`` 中，同时将其从 ``entries`` 移除，仅推送删除
        （服务端 ``apply_deletes`` 会据此写墓碑并把正文送入垃圾桶）。
        """
        with file_lock(_outbox_path()):
            outbox = _load_outbox()
            deletes = _load_deletes()
            if delete.get("date") == journal.today_utc8():
                entry_id = delete["entry_id"]
                outbox = [e for e in outbox if e.get("entry_id") != entry_id]
                if not any(d.get("entry_id") == entry_id for d in deletes):
                    deletes.append(delete)
            else:
                logger.warning(
                    "delete_expired skip entry_id=%s date=%s",
                    delete.get("entry_id"),
                    delete.get("date"),
                )
            _save_outbox(outbox, deletes)

    def enqueue_delete(self, entry: dict) -> None:
        """本地入队一条删除并唤醒后台同步线程（**离线可用、不阻塞**）。"""
        self._store_delete_in_outbox(
            {
                "entry_id": entry["entry_id"],
                "date": entry.get("date", ""),
                "entry": entry,
            }
        )
        self._outbox_event.set()

    def enqueue(self, entry: dict) -> None:
        """本地入队并唤醒后台同步线程（**不联网、不阻塞**）。"""
        self._store_in_outbox(entry)
        self._outbox_event.set()

    @staticmethod
    def _has_outbox_items() -> bool:
        with file_lock(_outbox_path()):
            return bool(_load_outbox() or _load_deletes())

    def background_sync_loop(
        self, *, initial_synced: bool = False, interval: float = 5.0
    ) -> None:
        """唯一后台同步线程：
        - 未同步（启动离线或中途断线）：每隔 interval 秒尝试重连并完整对账（full_sync）；
        - 已同步：在线空闲时零网络流量，有新记录/删除入队时立即冲刷离线队列（失败则转入重连）。
        """
        synced = initial_synced
        while True:
            if not synced:
                try:
                    self.run_full_sync()
                    synced = True
                except Exception as error:  # noqa: BLE001 - 后台线程必须自愈，绝不退出
                    logger.debug("background_full_sync_failed error=%s", error)
                    time.sleep(interval)
                continue
            self._outbox_event.wait(timeout=interval)
            self._outbox_event.clear()
            if not self._has_outbox_items():
                continue
            try:
                with self._sync_lock:
                    self.send_pending()
            except Exception as error:  # noqa: BLE001
                logger.debug("background_push_failed error=%s", error)
                synced = False

    def flush_pending_loop(self, interval: float = 5.0) -> None:
        """兼容入口：等价于从已同步态启动后台推送循环。"""
        self.background_sync_loop(initial_synced=True, interval=interval)

    def push_new(self, entry: dict) -> None:
        """先把条目写入 outbox，再尝试立即 push。离线则留在队列。"""
        self._store_in_outbox(entry)
        try:
            self.send_pending()
        except SyncError:
            pass

    def send_pending(self) -> dict:
        """冲刷离线队列：仅发“今天”的条目与删除；过期（date != 今天）直接作废清除。"""
        with file_lock(_outbox_path()):
            outbox = _load_outbox()
            deletes = _load_deletes()
            today = journal.today_utc8()
            pending = [e for e in outbox if e.get("date") == today]
            pending_deletes = [d for d in deletes if d.get("date") == today]
            if len(pending) != len(outbox) or len(pending_deletes) != len(deletes):
                _save_outbox(pending, pending_deletes)
            if not pending and not pending_deletes:
                return {
                    "accepted": [],
                    "token": _read_state(),
                    "entries": [],
                    "tombstones": [],
                }
        resp = self._call_raw(
            "push",
            {"entries": pending, "deletes": pending_deletes},
        )
        ok = bool(resp.get("ok"))
        code = resp.get("code")
        delta = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        if not ok and code != 422:
            raise SyncError(str(resp.get("error") or f"服务端返回 {code}"))
        rejected = set(delta.get("rejected") or [])
        accepted = set(delta.get("accepted") or [])
        removed = rejected | accepted if code == 422 else accepted
        with file_lock(_outbox_path()):
            current = _load_outbox()
            current_deletes = _load_deletes()
            _save_outbox(
                [e for e in current if e["entry_id"] not in removed],
                [d for d in current_deletes if d["entry_id"] not in removed],
            )
        if code == 422:
            return {
                "accepted": sorted(accepted),
                "token": _read_state(),
                "entries": [],
                "tombstones": [],
                "rejected": sorted(rejected),
            }
        self._apply_delta(delta)
        return delta

    # ---------- 完整同步（启动 / 重连自动对账） ----------

    def full_sync(self) -> None:
        """完整同步一次：冲刷离线队列 → 拉取今天全量合并 → 历史日与垃圾桶哈希对账 → 同步报告。"""
        self.send_pending()
        self.reconcile()
        self.sync_history_files()
        self.sync_reports()

    def run_full_sync(self) -> None:
        """与后台推送互斥地做一次完整同步。"""
        with self._sync_lock:
            self.full_sync()

    def reconcile(self) -> None:
        """拉取“今天”全量条目与墓碑，合并进本地“今天”文件。"""
        delta = self._call("pull")
        self._apply_delta(delta)

    def pull(self) -> None:
        self.reconcile()

    # ---------- 历史日与垃圾桶整文件校验 ----------

    def _fetch_record_file(self, name: str) -> str | None:
        try:
            data = self._call("records_file", {"name": name})
        except SyncError:
            return None
        content = data.get("content")
        return content if isinstance(content, str) else None

    @staticmethod
    def _file_sha256(path: Path) -> str:
        """规范化换行后算 SHA-256，与服务端一致，避免 Windows CRLF 导致哈希永不收敛。"""
        try:
            return hashlib.sha256(
                path.read_text(encoding="utf-8").encode("utf-8")
            ).hexdigest()
        except (OSError, UnicodeError):
            return ""

    def sync_history_files(self) -> None:
        """历史日（date < 今天）与垃圾桶哈希清单对账：仅哈希不同才整文件覆盖。"""
        records_dir = journal.records_dir()
        records_dir.mkdir(parents=True, exist_ok=True)
        today = journal.today_utc8()
        try:
            data = self._call("records_list") or {}
        except SyncError:
            return
        cloud = {f["date"]: f["sha256"] for f in (data.get("files") or [])}
        for date in sorted(cloud):
            if date == today:
                continue
            path = records_dir / f"{date}.md"
            if path.exists() and self._file_sha256(path) == cloud[date]:
                continue
            content = self._fetch_record_file(date)
            if content is None:
                continue
            atomic_write(path, content)
            logger.info("history_file_overwrite date=%s", date)
        trash_sha = data.get("trash")
        if trash_sha is not None:
            trash = records_dir / "trash.md"
            if not (trash.exists() and self._file_sha256(trash) == trash_sha):
                content = self._fetch_record_file("trash")
                if content is not None:
                    atomic_write(trash, content)
                    logger.info("trash_file_overwrite")
        local_files = {p.stem for p in records_dir.glob("*.md")}
        for date in sorted(local_files):
            if date == today or date == "trash":
                continue
            if date in cloud:
                continue
            try:
                (records_dir / f"{date}.md").unlink()
                logger.info("history_file_removed date=%s", date)
            except OSError:
                pass

    # ---------- 状态 ----------

    def status(self) -> dict:
        return self._call("status")

    # ---------- 报告同步 ----------

    def _report_content(self, rel: str) -> str | None:
        try:
            data = self._call("report_file", {"rel": rel})
        except SyncError:
            return None
        content = data.get("content")
        return content if isinstance(content, str) else None

    def sync_reports(self) -> None:
        """按云端报告哈希清单把报告同步到本地 AnalysisReports（云端为准）。"""
        data = self._call("reports_list") or {}
        cloud = {f["rel"]: f["sha256"] for f in (data.get("files") or [])}
        base = config.load()["client"]["analysis_dir"]
        base.mkdir(parents=True, exist_ok=True)
        base_resolved = base.resolve()
        for rel in sorted(cloud):
            target = (base / rel).resolve()
            if not target.is_relative_to(base_resolved):
                logger.warning("report_path_escapes_analysis_dir rel=%s", rel)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and self._file_sha256(target) == cloud[rel]:
                continue
            content = self._report_content(rel)
            if content is None:
                continue
            atomic_write(target, content)
        local = {
            p.relative_to(base_resolved).as_posix()
            for p in base_resolved.rglob("*.md")
            if p.is_file()
        }
        for rel in sorted(local - set(cloud)):
            try:
                (base / rel).unlink()
                logger.info("report_removed rel=%s", rel)
            except OSError:
                pass

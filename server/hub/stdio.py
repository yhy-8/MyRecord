"""SSH stdio JSON-Lines 同步会话（零监听端口）。

客户端通过一条常驻 SSH 子进程拉起 `python -m <pkg>.main stdio`，通过 stdin/stdout
以 UTF-8 JSON-Lines 协议交互：

客户端请求（每行一个 JSON 对象）：
  {"id": 1, "op": "ping"}
  {"id": 2, "op": "push", "device": "MK8", "entries": [...], "deletes": [...]}
  {"id": 3, "op": "pull", "device": "MK8"}
  {"id": 4, "op": "records_list", "device": "MK8"}
  {"id": 5, "op": "records_file", "device": "MK8", "name": "2026-07-14" | "trash"}
  {"id": 6, "op": "reports_list", "device": "MK8", "kind": ""}
  {"id": 7, "op": "report_file", "device": "MK8", "rel": "Weekly/..."}
  {"id": 8, "op": "status", "device": "MK8"}

服务端响应（每行一个 JSON 对象）：
  {"id": 1, "ok": true, "data": {...}}
  {"id": 2, "ok": false, "code": 422, "error": "expired", "data": {...}}

服务端主动推送事件（无 id 字段）：
  {"event": "ready", "version": 1}
  {"event": "today_changed", "data": {"token": ..., "entries": [...], "tombstones": [...]}}
  {"event": "reports_changed"}

纯数据同步 + 只读状态查询，不提供任何远程管理写接口；传输加密与认证完全由 OpenSSH 负责。
"""

import datetime
import hashlib
import json
import logging
import re
import sys
import threading
from pathlib import Path

from .store import today_utc8


logger = logging.getLogger(__name__)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_iso_date(value: object) -> bool:
    """判断是否为合法 YYYY-MM-DD（供 records_file 防路径穿越）。"""
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value):
        return False
    try:
        datetime.date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


class StdioSession:
    """单条 SSH stdio 同步会话：处理 JSON-Lines 请求并监测今天文件与报告变化主动推送。"""

    def __init__(
        self,
        store,
        *,
        list_reports=None,
        read_report=None,
        automation_status=None,
        status_ai=None,
        automation_state_path: Path | None = None,
        watch_interval: float = 1.5,
    ):
        self.store = store
        self.list_reports = list_reports or (lambda kind: [])
        self.read_report = read_report or (lambda rel: None)
        self.automation_status = automation_status or (lambda: {})
        self.status_ai = status_ai or (lambda: {})
        self.automation_state_path = (
            Path(automation_state_path) if automation_state_path is not None else None
        )
        self.watch_interval = float(watch_interval)
        self._write_lock = threading.Lock()
        self._token_lock = threading.Lock()
        self._last_today_token = self.store.today_state()["token"]

    # ---------- 单个请求分发 ----------

    def handle_request(self, req: dict) -> dict:
        req_id = req.get("id")
        op = str(req.get("op") or "").strip()
        device = str(req.get("device") or "").strip() or "unknown"
        try:
            if op == "ping":
                return {"id": req_id, "ok": True, "data": {"ok": True}}
            if op == "push":
                return self._push(req_id, device, req)
            if op == "pull":
                return self._pull(req_id, device)
            if op == "records_list":
                return self._records_list(req_id, device)
            if op == "records_file":
                return self._records_file(req_id, device, str(req.get("name") or ""))
            if op == "reports_list":
                return self._reports_list(req_id, device, str(req.get("kind") or ""))
            if op == "report_file":
                return self._report_file(req_id, device, str(req.get("rel") or ""))
            if op == "status":
                return self._status(req_id, device)
            return {"id": req_id, "ok": False, "code": 404, "error": f"unknown op: {op}"}
        except Exception as error:  # pragma: no cover - 防御性兜底
            logger.exception("stdio_op_error op=%s device=%s", op, device)
            return {"id": req_id, "ok": False, "code": 500, "error": str(error)}

    def _set_last_token(self, token: str) -> None:
        with self._token_lock:
            self._last_today_token = token

    def _push(self, req_id, device: str, req: dict) -> dict:
        entries = req.get("entries")
        deletes = req.get("deletes")
        if entries is None:
            entries = []
        if deletes is None:
            deletes = []
        if not isinstance(entries, list) or not isinstance(deletes, list):
            return {"id": req_id, "ok": False, "code": 400, "error": "bad request"}
        accepted, rejected = self.store.append_entries(device, entries)
        delete_accepted, delete_rejected = self.store.apply_deletes(device, deletes)
        accepted = accepted + delete_accepted
        rejected = rejected + delete_rejected
        state = self.store.today_state()
        self._set_last_token(state["token"])
        logger.info(
            "sync_push device=%s entries=%d deletes=%d accepted=%d rejected=%d token=%s",
            device,
            len(entries),
            len(deletes),
            len(accepted),
            len(rejected),
            state["token"],
        )
        if rejected:
            return {
                "id": req_id,
                "ok": False,
                "code": 422,
                "error": "expired",
                "data": {"accepted": accepted, "rejected": rejected},
            }
        return {
            "id": req_id,
            "ok": True,
            "data": {"accepted": accepted, **state},
        }

    def _pull(self, req_id, device: str) -> dict:
        delta = self.store.today_state()
        self._set_last_token(delta["token"])
        logger.info(
            "sync_pull device=%s token=%s entries=%d tombstones=%d",
            device,
            delta["token"],
            len(delta["entries"]),
            len(delta["tombstones"]),
        )
        return {"id": req_id, "ok": True, "data": delta}

    def _records_list(self, req_id, device: str) -> dict:
        records_dir = self.store.records_dir
        files = []
        trash_digest = None
        if records_dir and records_dir.is_dir():
            for path in sorted(records_dir.glob("*.md")):
                try:
                    digest = hashlib.sha256(
                        path.read_text(encoding="utf-8").encode("utf-8")
                    ).hexdigest()
                except (OSError, UnicodeError):
                    logger.warning("records_list_unreadable name=%s", path.stem)
                    digest = ""
                if path.stem == "trash":
                    trash_digest = digest
                    continue
                files.append({"date": path.stem, "sha256": digest})
        logger.info(
            "records_list device=%s count=%d trash=%s",
            device,
            len(files),
            trash_digest is not None,
        )
        payload = {"files": files}
        if trash_digest is not None:
            payload["trash"] = trash_digest
        return {"id": req_id, "ok": True, "data": payload}

    def _records_file(self, req_id, device: str, name: str) -> dict:
        name = name.strip("/")
        records_dir = self.store.records_dir
        if records_dir is None:
            return {"id": req_id, "ok": False, "code": 404, "error": "not found"}
        if name == "trash":
            target = (records_dir / "trash.md").resolve()
        else:
            if not _valid_iso_date(name):
                return {"id": req_id, "ok": False, "code": 400, "error": "bad date"}
            target = (records_dir / f"{name}.md").resolve()
        if not target.is_relative_to(records_dir.resolve()) or not target.is_file():
            logger.info("records_file device=%s name=%s status=404", device, name)
            return {"id": req_id, "ok": False, "code": 404, "error": "not found"}
        try:
            content = target.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return {"id": req_id, "ok": False, "code": 500, "error": "read failed"}
        logger.info(
            "records_file device=%s name=%s bytes=%d", device, name, len(content)
        )
        return {"id": req_id, "ok": True, "data": {"name": name, "content": content}}

    def _reports_list(self, req_id, device: str, kind: str) -> dict:
        files = self.list_reports(kind)
        entry = []
        for rel in files:
            content = self.read_report(rel)
            if content is None:
                continue
            entry.append(
                {
                    "rel": rel,
                    "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                }
            )
        logger.info(
            "reports_list device=%s kind=%s count=%d", device, kind, len(files)
        )
        return {"id": req_id, "ok": True, "data": {"files": entry}}

    def _report_file(self, req_id, device: str, rel: str) -> dict:
        rel = rel.strip("/")
        content = self.read_report(rel)
        if content is None:
            logger.info("report_read device=%s rel=%s status=404", device, rel)
            return {"id": req_id, "ok": False, "code": 404, "error": "not found"}
        logger.info(
            "report_read device=%s rel=%s bytes=%d", device, rel, len(content)
        )
        return {"id": req_id, "ok": True, "data": {"rel": rel, "content": content}}

    def _status(self, req_id, device: str) -> dict:
        entry_count, tombstone_count = self.store.today_file_counts()
        logger.info(
            "status_request device=%s entries=%d tombstones=%d",
            device,
            entry_count,
            tombstone_count,
        )
        return {
            "id": req_id,
            "ok": True,
            "data": {
                "entry_count": entry_count,
                "tombstone_count": tombstone_count,
                "automation": self.automation_status() or {},
                "ai": self.status_ai() or {},
            },
        }

    # ---------- 协议循环与文件变更推送 ----------

    def _emit(self, out_stream, obj: dict) -> bool:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                out_stream.write(line)
                out_stream.flush()
                return True
            except (BrokenPipeError, OSError, ValueError):
                return False

    def _watch_loop(self, out_stream, stop_event: threading.Event) -> None:
        """轻量监测：定期 stat 今天文件与自动任务状态文件，变化时主动推送给客户端。"""
        last_date = today_utc8()
        last_today_sig = _stat_sig(self.store.records_dir / f"{last_date}.md")
        last_auto_sig = (
            _stat_sig(self.automation_state_path)
            if self.automation_state_path is not None
            else None
        )
        while not stop_event.wait(self.watch_interval):
            cur_date = today_utc8()
            cur_today_sig = _stat_sig(self.store.records_dir / f"{cur_date}.md")
            if cur_date != last_date or cur_today_sig != last_today_sig:
                last_date = cur_date
                last_today_sig = cur_today_sig
                state = self.store.today_state()
                with self._token_lock:
                    changed = state["token"] != self._last_today_token
                    if changed:
                        self._last_today_token = state["token"]
                if changed:
                    if not self._emit(
                        out_stream, {"event": "today_changed", "data": state}
                    ):
                        return
            if self.automation_state_path is not None:
                cur_auto_sig = _stat_sig(self.automation_state_path)
                if cur_auto_sig != last_auto_sig:
                    last_auto_sig = cur_auto_sig
                    if not self._emit(out_stream, {"event": "reports_changed"}):
                        return

    def serve(self, in_stream, out_stream) -> int:
        """运行 stdio 循环直至 stdin 到达 EOF 或输出管道断开。"""
        if not self._emit(out_stream, {"event": "ready", "version": 1}):
            return 0
        stop_event = threading.Event()
        watcher = None
        if self.watch_interval > 0:
            watcher = threading.Thread(
                target=self._watch_loop,
                args=(out_stream, stop_event),
                daemon=True,
            )
            watcher.start()
        try:
            for raw_line in in_stream:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except ValueError:
                    if not self._emit(
                        out_stream,
                        {"id": None, "ok": False, "code": 400, "error": "invalid json"},
                    ):
                        break
                    continue
                if not isinstance(req, dict):
                    if not self._emit(
                        out_stream,
                        {"id": None, "ok": False, "code": 400, "error": "bad request"},
                    ):
                        break
                    continue
                resp = self.handle_request(req)
                if not self._emit(out_stream, resp):
                    break
        finally:
            stop_event.set()
            if watcher is not None:
                watcher.join(timeout=1.0)
        return 0


def serve_stdio(
    store,
    *,
    list_reports=None,
    read_report=None,
    automation_status=None,
    status_ai=None,
    automation_state_path: Path | None = None,
    watch_interval: float = 1.5,
    in_stream=None,
    out_stream=None,
) -> int:
    """入口：接管协议 stdout（把 sys.stdout 重定向到 stderr 防污染）并运行会话。"""
    redirect_stdout = out_stream is None
    real_in = in_stream if in_stream is not None else sys.stdin
    real_out = out_stream if out_stream is not None else sys.stdout
    orig_stdout = sys.stdout
    if redirect_stdout:
        sys.stdout = sys.stderr
    try:
        session = StdioSession(
            store,
            list_reports=list_reports,
            read_report=read_report,
            automation_status=automation_status,
            status_ai=status_ai,
            automation_state_path=automation_state_path,
            watch_interval=watch_interval,
        )
        return session.serve(real_in, real_out)
    finally:
        if redirect_stdout:
            sys.stdout = orig_stdout

"""client/sync.py 的 SSH 命令构造、错误分类、离线队列、422 拒绝与历史同步边界测试。"""

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from client import config as client_config
from client import identity as client_identity
from client import journal
from client import sync
from client.sync import (
    ConfigError,
    SSHTransport,
    SyncClient,
    SyncError,
    _classify_ssh_error,
    build_remote_command,
    build_ssh_command,
)

_TODAY = journal.today_utc8()
_YESTERDAY = "2000-01-01"


def _tmp(prefix):
    return Path(tempfile.mkdtemp(prefix=prefix))


def _cfg(records_dir, analysis_dir):
    return {
        "client": {
            "ssh": {
                "mode": "config",
                "remote_dir": "/opt/server",
                "config": {"host": "mybox"},
                "direct": {"host": "", "port": 22, "user": "", "identity": ""},
            },
            "device_name": "edge-host",
            "records_dir": records_dir,
            "analysis_dir": analysis_dir,
        }
    }


class SSHCommandBuilderTests(unittest.TestCase):
    """严格区分 config（复用 ~/.ssh/config）与 direct（显式标准 SSH 参数）两种模式。"""

    def test_config_mode_reuses_ssh_config_alias(self):
        argv, display, hint = build_ssh_command(
            {
                "mode": "config",
                "remote_dir": "/opt/myrecord_srv",
                "config": {"host": "myrecord"},
                "direct": {"host": "ignored", "port": 9999, "user": "ignored", "identity": ""},
            }
        )
        self.assertEqual("ssh", argv[0])
        self.assertIn("BatchMode=yes", argv)
        self.assertIn("ServerAliveInterval=15", argv)
        self.assertNotIn("-F", argv)
        self.assertNotIn("-p", argv)
        self.assertNotIn("-i", argv)
        self.assertEqual(["--", "myrecord"], argv[-3:-1])
        self.assertIn("/opt/myrecord_srv", argv[-1])
        self.assertEqual("ssh myrecord", display)
        self.assertEqual("ssh myrecord", hint)

    def test_direct_mode_ignores_ssh_config_and_passes_explicit_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "id_ed25519"
            key.write_text("dummy", encoding="utf-8")
            argv, display, hint = build_ssh_command(
                {
                    "mode": "direct",
                    "remote_dir": "~/my_srv",
                    "config": {"host": "ignored-alias"},
                    "direct": {
                        "host": "1.2.3.4",
                        "port": 2222,
                        "user": "ubuntu",
                        "identity": str(key),
                    },
                }
            )
        self.assertIn("-F", argv)
        self.assertEqual("none", argv[argv.index("-F") + 1])
        self.assertEqual("2222", argv[argv.index("-p") + 1])
        self.assertEqual(str(key), argv[argv.index("-i") + 1])
        self.assertIn("IdentitiesOnly=yes", argv)
        self.assertEqual(["--", "ubuntu@1.2.3.4"], argv[-3:-1])
        self.assertIn('"$HOME"/', argv[-1])
        self.assertEqual("ubuntu@1.2.3.4:2222", display)
        self.assertIn("-F none", hint)

    def test_rejects_option_injection_and_missing_fields(self):
        with self.assertRaises(ConfigError):
            build_ssh_command({"mode": "config", "remote_dir": "", "config": {"host": "x"}})
        with self.assertRaises(ConfigError):
            build_ssh_command(
                {"mode": "config", "remote_dir": "/srv", "config": {"host": "-oProxyCommand=evil"}}
            )
        with self.assertRaises(ConfigError):
            build_ssh_command(
                {"mode": "direct", "remote_dir": "/srv", "direct": {"host": "1.2.3.4", "port": 99999}}
            )
        with self.assertRaises(ConfigError):
            build_ssh_command(
                {
                    "mode": "direct",
                    "remote_dir": "/srv",
                    "direct": {"host": "1.2.3.4", "identity": "/nonexistent/key"},
                }
            )
        with self.assertRaises(ConfigError):
            build_ssh_command({"mode": "bogus", "remote_dir": "/srv"})

    def test_remote_command_prefers_server_pyz_and_falls_back_to_source(self):
        cmd = build_remote_command("/opt/my record's dir")
        self.assertIn('if [ -f "$d" ]; then exec python3 "$d" stdio; fi;', cmd)
        self.assertIn('if [ -f "$d/MyRecord-server.pyz" ]; then exec python3 "$d/MyRecord-server.pyz" stdio; fi;', cmd)
        self.assertIn('pkg=$(basename -- "$d")', cmd)
        self.assertIn('-m "$pkg.main" stdio', cmd)
        self.assertIn(".venv/bin/python", cmd)

    def test_remote_command_executes_real_pyz_in_hyphenated_dir_on_posix(self):
        """在 POSIX 下验证带连字符目录中的单文件 MyRecord-server.pyz 能通过 build_remote_command 拉起 stdio 并 ping 通。"""
        if sys.platform == "win32":
            self.skipTest("仅在 POSIX 上用 /bin/sh 验证远端命令")
        import shutil
        import zipapp

        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            shutil.copytree(
                Path(__file__).resolve().parent.parent / "server",
                stage / "server",
                ignore=shutil.ignore_patterns("__pycache__", "data", "config.yaml", ".venv", "backups"),
            )
            srv_dir = Path(tmp) / "my-record-srv"
            srv_dir.mkdir()
            pyz = srv_dir / "MyRecord-server.pyz"
            zipapp.create_archive(stage, pyz, main="server.__main__:main")

            # 目录路径与直接指向 .pyz 两种 remote_dir 写法都应成功
            for target in (str(srv_dir), str(pyz)):
                remote_cmd = build_remote_command(target)
                transport = SSHTransport(lambda cmd=remote_cmd: (["/bin/sh", "-c", cmd], "sh", "sh"))
                try:
                    resp = transport.request("ping", timeout=5.0)
                    self.assertTrue(resp["ok"])
                finally:
                    transport.close()

    def test_remote_command_executes_real_renamed_service_dir_on_posix(self):
        """在 POSIX 下用真实 /bin/sh 验证重命名后的服务文件夹能通过 build_remote_command 拉起 stdio 并 ping 通。"""
        if sys.platform == "win32":
            self.skipTest("仅在 POSIX 上用 /bin/sh 验证远端命令")
        import shutil

        with tempfile.TemporaryDirectory() as tmp:
            renamed = Path(tmp) / "myrecord_srv"
            shutil.copytree(
                Path(__file__).resolve().parent.parent / "server",
                renamed,
                ignore=shutil.ignore_patterns("__pycache__", "data", "config.yaml", ".venv"),
            )
            remote_cmd = build_remote_command(str(renamed))
            transport = SSHTransport(lambda: (["/bin/sh", "-c", remote_cmd], "sh", "sh"))
            try:
                resp = transport.request("ping", timeout=5.0)
                self.assertTrue(resp["ok"])
            finally:
                transport.close()


class SSHErrorClassificationTests(unittest.TestCase):
    def test_classifies_common_ssh_failures(self):
        self.assertIn(
            "指纹",
            _classify_ssh_error("Host key verification failed.", "ssh mybox"),
        )
        self.assertIn(
            "ssh mybox",
            _classify_ssh_error("Host key verification failed.", "ssh mybox"),
        )
        self.assertIn(
            "认证失败",
            _classify_ssh_error("Permission denied (publickey).", "ssh mybox"),
        )
        self.assertIn(
            "连接被拒绝",
            _classify_ssh_error("ssh: connect to host x port 22: Connection refused", "ssh x"),
        )
        self.assertIn(
            "超时",
            _classify_ssh_error("Connection timed out", "ssh x"),
        )
        self.assertIn(
            "remote_dir",
            _classify_ssh_error("ModuleNotFoundError: No module named 'foo.main'", "ssh x"),
        )


class SSHTransportEdgeTests(unittest.TestCase):
    def test_missing_ssh_binary_raises_clear_sync_error(self):
        transport = SSHTransport(lambda: (["__definitely_no_such_ssh_bin__"], "ssh x", "ssh x"))
        with self.assertRaises(SyncError) as ctx:
            transport.ensure_connected(timeout=2.0)
        self.assertIn("未找到 ssh 命令", str(ctx.exception))

    def test_skips_banner_noise_before_ready_frame(self):
        script = (
            "import json, sys; "
            "print('Welcome banner line', flush=True); "
            "print(json.dumps({'event': 'ready', 'version': 1}), flush=True); "
            "req = json.loads(sys.stdin.readline()); "
            "print(json.dumps({'id': req['id'], 'ok': True, 'data': {'ok': True}}), flush=True)"
        )
        transport = SSHTransport(lambda: ([sys.executable, "-u", "-c", script], "ssh x", "ssh x"))
        try:
            resp = transport.request("ping", timeout=3.0)
            self.assertTrue(resp["ok"])
        finally:
            transport.close()

    def test_auto_reconnects_once_when_idle_pipe_exits(self):
        """复用的旧管道静默退出后，下一次 request 自动重建管道并成功返回。"""
        script = (
            "import json, sys; "
            "print(json.dumps({'event': 'ready', 'version': 1}), flush=True); "
            "req = json.loads(sys.stdin.readline()); "
            "print(json.dumps({'id': req['id'], 'ok': True, 'data': {'ok': True}}), flush=True)"
            # 处理完 1 条请求后进程立即退出（模拟空闲连接断掉）
        )
        transport = SSHTransport(lambda: ([sys.executable, "-u", "-c", script], "ssh x", "ssh x"))
        try:
            self.assertTrue(transport.request("ping", timeout=3.0)["ok"])
            # 等子进程退出后再发第二次请求：应自动重连并成功
            time.sleep(0.1)
            self.assertTrue(transport.request("ping", timeout=3.0)["ok"])
        finally:
            transport.close()

    def test_timeout_does_not_silently_retry_twice(self):
        """响应超时不应触发自动重连重试（避免单次卡顿翻倍）。"""
        starts = {"count": 0}
        script = (
            "import json, sys, time; "
            "print(json.dumps({'event': 'ready', 'version': 1}), flush=True); "
            "req1 = json.loads(sys.stdin.readline()); "
            "print(json.dumps({'id': req1['id'], 'ok': True, 'data': {'ok': True}}), flush=True); "
            "sys.stdin.readline(); "
            "time.sleep(5)"
        )

        def provider():
            starts["count"] += 1
            return [sys.executable, "-u", "-c", script], "ssh x", "ssh x"

        transport = SSHTransport(provider)
        try:
            self.assertTrue(transport.request("ping", timeout=3.0)["ok"])
            self.assertEqual(1, starts["count"])
            with self.assertRaisesRegex(SyncError, "超时"):
                transport.request("ping", timeout=0.15)
            # 超时不重建重试：仍只拉起过 1 次子进程
            self.assertEqual(1, starts["count"])
        finally:
            transport.close()


class SyncClientEdgeBase(unittest.TestCase):
    def setUp(self):
        self._root = _tmp("myrecord-client-")
        records = self._root / "Records"
        analysis = self._root / "AnalysisReports"
        state = self._root / "state"
        records.mkdir(parents=True, exist_ok=True)
        analysis.mkdir(parents=True, exist_ok=True)
        state.mkdir(parents=True, exist_ok=True)
        self.config = _cfg(records, analysis)
        self.patches = [
            patch.object(sync, "_outbox_path", return_value=state / "outbox.json"),
            patch.object(client_config, "load", return_value=self.config),
            patch.object(client_identity, "device_name", return_value="edge-host"),
        ]
        for p in self.patches:
            p.start()
        self.client = SyncClient(command_provider=lambda: (["true"], "ssh x", "ssh x"))
        self.records = records

    def tearDown(self):
        self.client.close()
        for p in reversed(self.patches):
            p.stop()

    def _write_local(self, date, content):
        path = self.records / f"{date}.md"
        path.write_text(content, encoding="utf-8")
        return path


class SendPendingTests(SyncClientEdgeBase):
    def test_send_pending_422_drops_rejected_keeps_others(self):
        sync._save_outbox(
            [
                {"entry_id": "a", "date": _TODAY, "text": "x"},
                {"entry_id": "b", "date": _TODAY, "text": "y"},
            ]
        )
        self.client._call_raw = lambda op, payload=None: {
            "ok": False,
            "code": 422,
            "error": "expired",
            "data": {"rejected": ["a"], "accepted": []},
        }
        result = self.client.send_pending()
        self.assertEqual(["a"], result.get("rejected"))
        self.assertEqual(["b"], [e["entry_id"] for e in sync._load_outbox()])
        self.assertNotIn("token", result)

    def test_send_pending_500_raises_and_keeps_outbox(self):
        sync._save_outbox([{"entry_id": "a", "date": _TODAY, "text": "x"}])
        self.client._call_raw = lambda op, payload=None: {
            "ok": False,
            "code": 500,
            "error": "boom",
        }
        with self.assertRaises(SyncError):
            self.client.send_pending()
        self.assertEqual(1, len(sync._load_outbox()))

    def test_send_pending_200_removes_accepted(self):
        sync._save_outbox([{"entry_id": "a", "date": _TODAY, "text": "x"}])
        self.client._call_raw = lambda op, payload=None: {
            "ok": True,
            "data": {"accepted": ["a"], "entries": [], "tombstones": []},
        }
        self.client.send_pending()
        self.assertEqual([], sync._load_outbox())


class EnqueueNonBlockingTests(SyncClientEdgeBase):
    def test_enqueue_writes_outbox_without_touching_transport(self):
        entry = {"entry_id": "a", "date": _TODAY, "ts": 1, "tag": "", "text": "x"}
        self.client._call_raw = lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应触网"))
        self.client.enqueue(entry)
        self.client.enqueue(entry)
        self.assertEqual(["a"], [e["entry_id"] for e in sync._load_outbox()])
        self.assertTrue(self.client._outbox_event.is_set())

    def test_background_sync_loop_sends_queued_entry(self):
        self.client._call_raw = lambda op, payload=None: {
            "ok": True,
            "data": {"accepted": ["a"], "entries": [], "tombstones": []},
        }
        self.client.enqueue({"entry_id": "a", "date": _TODAY, "ts": 1, "tag": "", "text": "x"})
        thread = threading.Thread(
            target=self.client.background_sync_loop,
            kwargs={"initial_synced": True, "interval": 0.02},
            daemon=True,
        )
        thread.start()
        for _ in range(200):
            if not sync._load_outbox():
                break
            time.sleep(0.01)
        self.assertEqual([], sync._load_outbox())


class OutboxDeleteTests(SyncClientEdgeBase):
    def test_enqueue_delete_removes_unsent_entry_from_outbox(self):
        entry = {"entry_id": "d1", "date": _TODAY, "ts": 5, "text": "x"}
        self.client.enqueue(entry)
        self.assertEqual(["d1"], [e["entry_id"] for e in sync._load_outbox()])
        self.client.enqueue_delete(entry)
        self.assertEqual([], sync._load_outbox())
        self.assertEqual(["d1"], [d["entry_id"] for d in sync._load_deletes()])

    def test_send_pending_pushes_delete_and_clears(self):
        seen = {}

        def fake_raw(op, payload=None):
            seen["payload"] = payload
            return {"ok": True, "data": {"accepted": ["d1"], "entries": [], "tombstones": []}}

        self.client._call_raw = fake_raw
        self.client.enqueue_delete({"entry_id": "d1", "date": _TODAY, "ts": 5, "text": "x"})
        self.client.send_pending()
        self.assertEqual([], sync._load_deletes())
        self.assertEqual(["d1"], [d["entry_id"] for d in seen["payload"]["deletes"]])

    def test_send_pending_drops_expired_delete_without_network(self):
        sync._save_outbox([], [{"entry_id": "old", "date": "2000-01-01", "entry": {}}])
        self.client._call_raw = lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应触网"))
        self.client.send_pending()
        self.assertEqual([], sync._load_deletes())


class HistorySyncErrorTests(SyncClientEdgeBase):
    def test_sync_history_files_pulls_trash_file(self):
        def fake_call(op, payload=None):
            if op == "records_list":
                return {"files": [], "trash": "deadbeef"}
            if op == "records_file" and payload == {"name": "trash"}:
                return {"name": "trash", "content": "<!-- myrecord-time:1 -->\n**08:00:** 已删\n\n"}
            raise SyncError("not found")

        self.client._call = fake_call
        self.client.sync_history_files()
        self.assertIn("已删", (self.records / "trash.md").read_text(encoding="utf-8"))

    def test_sync_history_files_survives_error_and_keeps_empty_sha(self):
        path = self._write_local(_YESTERDAY, "# old\n内容")
        self.client._call = lambda *a, **k: (_ for _ in ()).throw(SyncError("down"))
        self.client.sync_history_files()
        self.assertTrue(path.exists())

        def empty_sha(op, payload=None):
            if op == "records_list":
                return {"files": [{"date": _YESTERDAY, "sha256": ""}]}
            raise SyncError("read failed")

        self.client._call = empty_sha
        self.client.sync_history_files()
        self.assertTrue(path.exists())

    def test_sync_history_files_removes_local_extra_when_online(self):
        path = self._write_local(_YESTERDAY, "# old 本地多余\n内容")
        self.client._call = lambda op, payload=None: {"files": [{"date": _TODAY, "sha256": "x"}]}
        self.client.sync_history_files()
        self.assertFalse(path.exists())


class ReportSyncCleanupTests(SyncClientEdgeBase):
    def test_sync_reports_removes_stale_local_report(self):
        base = self.config["client"]["analysis_dir"]
        stale = base / "Monthly" / "2026-07.md"
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_text("# 旧报告", encoding="utf-8")
        self.client._call = lambda op, payload=None: (
            {"files": [{"rel": "Weekly/2026-07-06_to_2026-07-12.md", "sha256": "x"}]}
            if op == "reports_list"
            else {"content": "# 新周报"}
        )
        self.client.sync_reports()
        self.assertFalse(stale.exists())


if __name__ == "__main__":
    unittest.main()

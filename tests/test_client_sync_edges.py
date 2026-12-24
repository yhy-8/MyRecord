"""client/sync.py 的 SSH 命令构造、错误分类、CRDT 并发删除、422 跨天与历史同步边界测试。"""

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
        self.assertNotIn("-F", argv)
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
        self.assertIn('exec python3 -m "$pkg.main" stdio', cmd)
        self.assertNotIn(".venv", cmd)

    def test_remote_command_executes_real_pyz_and_renamed_source_on_posix(self):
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
            zipapp.create_archive(stage, pyz, main="server.__main__:entrypoint")

            for target in (str(srv_dir), str(pyz)):
                remote_cmd = build_remote_command(target)
                transport = SSHTransport(lambda cmd=remote_cmd: (["/bin/sh", "-c", cmd], "sh", "sh"))
                try:
                    self.assertTrue(transport.request("ping", timeout=5.0)["ok"])
                finally:
                    transport.close()


class SSHErrorClassificationTests(unittest.TestCase):
    def test_classifies_common_ssh_failures(self):
        self.assertIn("指纹", _classify_ssh_error("Host key verification failed.", "ssh mybox"))
        self.assertIn("认证失败", _classify_ssh_error("Permission denied (publickey).", "ssh mybox"))
        self.assertIn("连接被拒绝", _classify_ssh_error("ssh: connect to host x: Connection refused", "ssh x"))
        self.assertIn("超时", _classify_ssh_error("Connection timed out", "ssh x"))
        self.assertIn("remote_dir", _classify_ssh_error("ModuleNotFoundError: No module named 'foo.main'", "ssh x"))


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
            self.assertTrue(transport.request("ping", timeout=3.0)["ok"])
        finally:
            transport.close()

    def test_auto_reconnects_once_when_idle_pipe_exits(self):
        script = (
            "import json, sys; "
            "print(json.dumps({'event': 'ready', 'version': 1}), flush=True); "
            "req = json.loads(sys.stdin.readline()); "
            "print(json.dumps({'id': req['id'], 'ok': True, 'data': {'ok': True}}), flush=True)"
        )
        transport = SSHTransport(lambda: ([sys.executable, "-u", "-c", script], "ssh x", "ssh x"))
        try:
            self.assertTrue(transport.request("ping", timeout=3.0)["ok"])
            time.sleep(0.1)
            self.assertTrue(transport.request("ping", timeout=3.0)["ok"])
        finally:
            transport.close()

    def test_timeout_does_not_silently_retry_twice(self):
        starts = {"count": 0}
        script = (
            "import json, sys, time; "
            "print(json.dumps({'event': 'ready', 'version': 1}), flush=True); "
            "req1 = json.loads(sys.stdin.readline()); "
            "print(json.dumps({'id': req1['id'], 'ok': True, 'data': {'ok': True}}), flush=True); "
            "sys.stdin.readline(); time.sleep(5)"
        )

        def provider():
            starts["count"] += 1
            return [sys.executable, "-u", "-c", script], "ssh x", "ssh x"

        transport = SSHTransport(provider)
        try:
            self.assertTrue(transport.request("ping", timeout=3.0)["ok"])
            with self.assertRaisesRegex(SyncError, "超时"):
                transport.request("ping", timeout=0.15)
            self.assertEqual(1, starts["count"])
        finally:
            transport.close()


class SyncClientEdgeBase(unittest.TestCase):
    def setUp(self):
        self._root = _tmp("myrecord-client-")
        records = self._root / "Records"
        analysis = self._root / "AnalysisReports"
        records.mkdir(parents=True, exist_ok=True)
        analysis.mkdir(parents=True, exist_ok=True)
        self.config = _cfg(records, analysis)
        self.patches = [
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


class CRDTBackgroundSyncTests(SyncClientEdgeBase):
    def test_sync_today_422_raises_for_full_reconcile(self):
        self.client._call_raw = lambda op, payload=None: {
            "ok": False,
            "code": 422,
            "error": "expired",
        }
        with self.assertRaisesRegex(SyncError, "跨天"):
            self.client.sync_today()

    def test_concurrent_delete_during_inflight_sync_triggers_followup_sync(self):
        """在途 sync_today 发送 E1 期间用户 /d 删除 E1：
        1) 返回的云端 delta 不得复活本地已删的 E1；
        2) 代际号 _local_gen 递增，后台线程立即自动补发第二次 sync_today 把墓碑同步到云端。
        """
        entry = {"ts": 1717200100000, "device_id": "edge-host", "date": _TODAY, "text": "刚写就删"}
        journal.append_record(entry)
        self.client.notify_local_change()

        seen_payloads: list[dict] = []
        done = threading.Event()

        def fake_raw(op, payload=None):
            seen_payloads.append(payload)
            if len(seen_payloads) == 1:
                # 第一次同步在途期间主线程执行 /d 删除
                latest = journal.latest_local_entry(_TODAY)
                journal.delete_record(latest)
                self.client.notify_local_change()
                return {"ok": True, "data": {"entries": [entry], "tombstones": []}}
            done.set()
            return {"ok": True, "data": {"entries": [], "tombstones": [{"ts": entry["ts"], "date": _TODAY}]}}

        self.client._call_raw = fake_raw
        thread = threading.Thread(
            target=self.client.background_sync_loop,
            kwargs={"initial_synced": True, "interval": 0.02},
            daemon=True,
        )
        thread.start()
        self.assertTrue(done.wait(timeout=3.0), "后台线程应立即自动补发第二次同步推送墓碑")
        self.assertEqual([entry["ts"]], [d["ts"] for d in seen_payloads[1]["deletes"]])
        # 本地文件仍为墓碑，未被第一次返回的云端条目复活
        day_text = (self.records / f"{_TODAY}.md").read_text(encoding="utf-8")
        self.assertNotIn("刚写就删", day_text)
        self.assertIn("myrecord-tombstone-time:1717200100000", day_text)

    def test_today_local_state_handles_missing_and_present_trash_bodies(self):
        day_file = self.records / f"{_TODAY}.md"
        day_file.write_text(
            f"# {_TODAY}\n\n<summary>\n暂无今日总结。\n</summary>\n\n---\n"
            "## 原始记录流\n\n"
            "<!-- myrecord-tombstone-time:1717200100000 -->\n"
            "<!-- myrecord-tombstone-time:1717200200000 -->\n",
            encoding="utf-8",
        )
        (self.records / "trash.md").write_text(
            "<!-- myrecord-time:1717200200000 -->\n**09:30:** 已删正文\n",
            encoding="utf-8",
        )
        entries, deletes = journal.today_local_state(_TODAY)
        self.assertEqual([], entries)
        by_ts = {d["ts"]: d for d in deletes}
        self.assertIsNone(by_ts[1717200100000]["entry"])
        self.assertEqual(1717200100000, by_ts[1717200100000]["ts"])
        self.assertIsNotNone(by_ts[1717200200000]["entry"])
        self.assertEqual("已删正文", by_ts[1717200200000]["entry"]["text"])


class HistoryAndReportSyncEdgeTests(SyncClientEdgeBase):
    def test_sync_history_files_pulls_trash_and_cleans_extra_and_blocks_traversal(self):
        stale = self._write_local(_YESTERDAY, "# old 本地多余\n内容")

        def fake_call(op, payload=None):
            if op == "records_list":
                return {
                    "files": [
                        {"date": _TODAY, "sha256": "x"},
                        {"date": "../escape", "sha256": "a" * 64},
                        {"date": "notes", "sha256": "b" * 64},
                    ],
                    "trash": "deadbeef",
                }
            if op == "records_file" and payload == {"name": "trash"}:
                return {"name": "trash", "content": "<!-- myrecord-time:1 -->\n**08:00:** 已删\n"}
            raise SyncError("unexpected")

        self.client._call = fake_call
        self.client.sync_history_files()
        self.assertFalse(stale.exists())
        self.assertFalse((self.records.parent / "escape.md").exists())
        self.assertFalse((self.records / "notes.md").exists())
        self.assertIn("已删", (self.records / "trash.md").read_text(encoding="utf-8"))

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

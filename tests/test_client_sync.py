"""客户端同步 E2E 测试：真实 Store + 真实单线程 stdio 子进程管道 + 薄客户端 SyncClient。

覆盖：
- 写后即 push（离线队列 + 立即推送）→ 服务端合并、客户端对账
- 双设备同步：A 写入，B 拉取收到同一条目
- 离线写入 + 离线 /d 删除 → 上线同步写入墓碑并移入垃圾桶；过期未同步删除自动作废
- tombstone 防复活：A 删除本地最新一条，B 上线拉取后移除且不推回
- 多端离线乱序写入收敛时间序、与服务端文件逐字节一致
- 离线队列保留与上线冲刷、历史日/垃圾桶/报告哈希对账与路径穿越兜底
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.hub.store import Store

from client import config as client_config
from client import identity as client_identity
from client import journal
from client import sync
from client.sync import ConfigError, SyncClient


_TODAY = journal.today_utc8()
_REPO_ROOT = Path(__file__).resolve().parent.parent


def _tmp_dir(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def _client_settings(records_dir: Path, analysis_dir: Path) -> dict:
    return {
        "client": {
            "ssh": {
                "mode": "config",
                "remote_dir": "/srv/server",
                "config": {"host": "mybox"},
                "direct": {"host": "", "port": 22, "user": "", "identity": ""},
            },
            "device_name": "",
            "records_dir": records_dir,
            "analysis_dir": analysis_dir,
        }
    }


def _stdio_subprocess_cmd(data_dir: Path) -> list[str]:
    """拉起本地真实子进程运行 server.hub.stdio（不依赖外部 sshd，完整走真实管道与 JSON-Lines）。"""
    script = "\n".join(
        [
            "import sys",
            "from pathlib import Path",
            f"sys.path.insert(0, {str(_REPO_ROOT)!r})",
            "from server.hub.store import Store",
            "from server.hub.stdio import serve_stdio",
            f"data = Path({str(data_dir)!r})",
            "base = data / 'AnalysisReports'",
            "def list_reports(kind=''):",
            "    if not base.exists():",
            "        return []",
            "    b = base.resolve()",
            "    p = (base / (kind or '').strip('/')).resolve()",
            "    if not p.is_relative_to(b) or not p.is_dir():",
            "        return []",
            "    return sorted(x.relative_to(b).as_posix() for x in p.rglob('*.md'))",
            "def read_report(rel):",
            "    b = base.resolve()",
            "    t = (base / rel).resolve()",
            "    return t.read_text(encoding='utf-8') if t.is_relative_to(b) and t.is_file() else None",
            "store = Store(data / 'Records')",
            "raise SystemExit(serve_stdio(store, list_reports=list_reports, read_report=read_report))",
        ]
    )
    return [sys.executable, "-u", "-c", script]


class ClientSyncE2ETestBase(unittest.TestCase):
    def setUp(self):
        self._real_state_path = sync._state_path
        self._real_outbox_path = sync._outbox_path
        self._real_config_load = client_config.load
        self._real_device_name = client_identity.device_name
        self._data = _tmp_dir("myrecord-srv-")
        self.store = Store(self._data / "Records")
        self.device_a = "e2e-a"
        self.device_b = "e2e-b"
        self._clients: list[SyncClient] = []

    def tearDown(self):
        for c in self._clients:
            c.close()
        sync._state_path = self._real_state_path
        sync._outbox_path = self._real_outbox_path
        client_config.load = self._real_config_load
        client_identity.device_name = self._real_device_name

    def _online_provider(self):
        cmd = _stdio_subprocess_cmd(self._data)
        return lambda: (cmd, "ssh test-srv", "ssh test-srv")

    @staticmethod
    def _offline_provider():
        # 立即以非零码退出并输出 stderr，模拟 SSH 网络不可达。
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.stderr.write('ssh: connect to host x: Connection refused\\n'); sys.exit(255)",
        ]
        return lambda: (cmd, "ssh offline-srv", "ssh offline-srv")

    def _new_client(self, device: str, root: Path, *, online: bool = True):
        records = root / "Records"
        analysis = root / "AnalysisReports"
        state = root / "state"
        records.mkdir(parents=True, exist_ok=True)
        analysis.mkdir(parents=True, exist_ok=True)
        state.mkdir(parents=True, exist_ok=True)
        patches = [
            patch.object(sync, "_state_path", return_value=state / "state.json"),
            patch.object(sync, "_outbox_path", return_value=state / "outbox.json"),
            patch.object(
                client_config, "load", return_value=_client_settings(records, analysis)
            ),
            patch.object(client_identity, "device_name", return_value=device),
        ]
        for p in patches:
            p.start()
        provider = self._online_provider() if online else self._offline_provider()
        client = SyncClient(command_provider=provider)
        self._clients.append(client)
        return client, patches

    def _stop(self, patches, client: SyncClient | None = None) -> None:
        if client is not None:
            client.close()
        for p in patches:
            p.stop()

    def _entry(self, device, seq, ts, text, date=_TODAY):
        return {
            "entry_id": f"{device}-{seq}",
            "device_id": device,
            "date": date,
            "ts": ts,
            "tag": "",
            "text": text,
        }


class WritePushReconcileTest(ClientSyncE2ETestBase):
    def test_push_and_reconcile_back_to_local(self):
        client_a, pa = self._new_client(self.device_a, _tmp_dir("cli-a-"))
        try:
            client_a.pull()
            client_a.push_new(self._entry(self.device_a, 1, 1717200000, "第一条记录"))
            day = journal.day_path(_TODAY).read_text(encoding="utf-8")
            self.assertIn("第一条记录", day)
            self.assertIn(f"{self.device_a}-1", day)
        finally:
            self._stop(pa, client_a)


class FanoutBetweenDevicesTest(ClientSyncE2ETestBase):
    def test_device_b_receives_via_pull(self):
        root_a = _tmp_dir("cli-a-")
        root_b = _tmp_dir("cli-b-")
        client_a, pa = self._new_client(self.device_a, root_a)
        try:
            client_a.push_new(self._entry(self.device_a, 1, 1717200000, "来自设备A"))
        finally:
            self._stop(pa, client_a)
        client_b, pb = self._new_client(self.device_b, root_b)
        try:
            client_b.pull()
            content = (root_b / "Records" / f"{_TODAY}.md").read_text(encoding="utf-8")
            self.assertIn("来自设备A", content)
            self.assertIn(f"{self.device_a}-1", content)
        finally:
            self._stop(pb, client_b)

    def test_offline_write_then_offline_delete_syncs_tombstone_and_trash(self):
        """离线写入后又离线 /d 删除：上线后服务端仅写入墓碑并将正文入垃圾桶，不留下正文。"""
        root_a = _tmp_dir("cli-offdel-")
        entry = self._entry(self.device_a, 7, 1717200050, "离线建后又删")
        offline, po = self._new_client(self.device_a, root_a, online=False)
        try:
            journal.append_record(entry)
            offline.enqueue(entry)
            latest = journal.latest_local_entry(_TODAY)
            self.assertEqual(entry["entry_id"], latest["entry_id"])
            self.assertTrue(journal.delete_record(latest))
            offline.enqueue_delete(latest)
            # 待推条目已合并移除，只保留删除操作
            self.assertEqual([], sync._load_outbox())
            self.assertEqual([entry["entry_id"]], [d["entry_id"] for d in sync._load_deletes()])
        finally:
            self._stop(po, offline)

        online, pa = self._new_client(self.device_a, root_a, online=True)
        try:
            online.full_sync()
            state = self.store.today_state()
            self.assertEqual([], state["entries"])
            self.assertEqual([entry["entry_id"]], [t["entry_id"] for t in state["tombstones"]])
            trash = (self.store.records_dir / "trash.md").read_text(encoding="utf-8")
            self.assertIn("离线建后又删", trash)
            self.assertEqual([], sync._load_deletes())
        finally:
            self._stop(pa, online)


class TombstoneAntiResurrectionTest(ClientSyncE2ETestBase):
    def test_deleted_entry_not_resurrected_on_b(self):
        root_a = _tmp_dir("cli-a-")
        root_b = _tmp_dir("cli-b-")
        client_a, pa = self._new_client(self.device_a, root_a)
        try:
            client_a.push_new(self._entry(self.device_a, 1, 1717200060, "将被删除"))
        finally:
            self._stop(pa, client_a)

        client_b, pb = self._new_client(self.device_b, root_b)
        try:
            client_b.pull()
            b_file = root_b / "Records" / f"{_TODAY}.md"
            self.assertIn("将被删除", b_file.read_text(encoding="utf-8"))
        finally:
            self._stop(pb, client_b)

        client_a, pa = self._new_client(self.device_a, root_a)
        try:
            latest = journal.latest_local_entry(_TODAY)
            self.assertEqual(latest["entry_id"], f"{self.device_a}-1")
            self.assertTrue(journal.delete_record(latest))
            client_a.enqueue_delete(latest)
            client_a.send_pending()
        finally:
            self._stop(pa, client_a)

        client_b, pb = self._new_client(self.device_b, root_b)
        try:
            client_b.pull()
            b_content = (root_b / "Records" / f"{_TODAY}.md").read_text(encoding="utf-8")
            self.assertNotIn("将被删除", b_content)
            self.assertIn("myrecord-tombstone", b_content)
            client_b.send_pending()
            status = client_b.status()
            self.assertEqual(0, status["entry_count"])
            self.assertEqual(1, status["tombstone_count"])
        finally:
            self._stop(pb, client_b)


class OutboxRepushResurrectionTest(ClientSyncE2ETestBase):
    def test_tombstoned_entry_not_resurrected_by_outbox_repush(self):
        root_a = _tmp_dir("cli-repush-a-")
        root_b = _tmp_dir("cli-repush-b-")
        client_a, pa = self._new_client(self.device_a, root_a)
        try:
            client_a.push_new(self._entry(self.device_a, 1, 1717200060, "将被删"))
            latest = journal.latest_local_entry(_TODAY)
            self.assertTrue(journal.delete_record(latest))
            client_a.enqueue_delete(latest)
            client_a.send_pending()
        finally:
            self._stop(pa, client_a)

        client_b, pb = self._new_client(self.device_b, root_b)
        try:
            outbox_path = root_b / "state" / "outbox.json"
            outbox_path.write_text(
                json.dumps({"entries": [self._entry(self.device_a, 1, 1717200060, "将被删")]}),
                encoding="utf-8",
            )
            client_b.send_pending()
            state = self.store.today_state()
            self.assertEqual([], state["entries"])
            self.assertEqual(1, len(state["tombstones"]))
            self.assertEqual([], json.loads(outbox_path.read_text(encoding="utf-8"))["entries"])
        finally:
            self._stop(pb, client_b)


class MultiClientConsistencyTest(ClientSyncE2ETestBase):
    def test_multi_device_offline_recording_converges_to_time_order(self):
        root_a = _tmp_dir("mc-a-")
        root_b = _tmp_dir("mc-b-")
        self.store.append_entries(
            self.device_a,
            [{"entry_id": "late", "date": _TODAY, "ts": 1717200120, "tag": "", "text": "A-晚"}],
        )
        self.store.append_entries(
            self.device_b,
            [{"entry_id": "early", "date": _TODAY, "ts": 1717200000, "tag": "", "text": "B-早"}],
        )
        for dev, root in ((self.device_a, root_a), (self.device_b, root_b)):
            c, p = self._new_client(dev, root)
            try:
                c.full_sync()
            finally:
                self._stop(p, c)
        for root in (root_a, root_b):
            content = (root / "Records" / f"{_TODAY}.md").read_text(encoding="utf-8")
            self.assertLess(content.index("B-早"), content.index("A-晚"))

    def test_client_matches_server_file_after_reconcile(self):
        root = _tmp_dir("mc-consist-")
        self.store.append_entries(
            self.device_a,
            [
                {"entry_id": "1717200000", "date": _TODAY, "ts": 1717200000, "tag": "", "text": "早"},
                {"entry_id": "1717200120", "date": _TODAY, "ts": 1717200120, "tag": "", "text": "晚"},
            ],
        )
        mid = {"entry_id": "1717200060", "date": _TODAY, "ts": 1717200060, "tag": "", "text": "中"}
        self.store.append_entries(self.device_b, [mid])
        self.store.apply_deletes(self.device_b, [{"entry_id": "1717200060", "date": _TODAY, "entry": mid}])
        client, pat = self._new_client(self.device_a, root)
        try:
            client.full_sync()
            client_content = (root / "Records" / f"{_TODAY}.md").read_text(encoding="utf-8")
            server_content = (self.store.records_dir / f"{_TODAY}.md").read_text(encoding="utf-8")
            self.assertEqual(client_content, server_content)
        finally:
            self._stop(pat, client)


class OfflineQueueAndFullSyncTest(ClientSyncE2ETestBase):
    def test_offline_push_queues_then_flushes_when_online(self):
        root = _tmp_dir("cli-off-")
        entry = self._entry(self.device_a, 1, 1717200000, "离线写入")
        offline, po = self._new_client(self.device_a, root, online=False)
        try:
            journal.append_record(entry)
            offline.push_new(entry)
            self.assertIn("离线写入", journal.day_path(_TODAY).read_text(encoding="utf-8"))
            self.assertIn("离线写入", (root / "state" / "outbox.json").read_text(encoding="utf-8"))
        finally:
            self._stop(po, offline)

        online, pa = self._new_client(self.device_b, root, online=True)
        try:
            online.send_pending()
            self.assertEqual(1, online.status()["entry_count"])
            self.assertEqual([], json.loads((root / "state" / "outbox.json").read_text(encoding="utf-8"))["entries"])
        finally:
            self._stop(pa, online)

    def test_full_sync_pulls_reports_and_recovers_missing_local_file(self):
        weekly = self._data / "AnalysisReports" / "Weekly"
        weekly.mkdir(parents=True, exist_ok=True)
        (weekly / "2024-05-27_to_2024-06-02.md").write_text("# 周报内容\n", encoding="utf-8")
        self.store.append_entries(
            "MK8",
            [{"entry_id": "r1", "date": _TODAY, "ts": 1717200000, "tag": "", "text": "云端内容"}],
        )
        root = _tmp_dir("cli-full-")
        client, pat = self._new_client(self.device_a, root)
        try:
            client.full_sync()
            day_file = root / "Records" / f"{_TODAY}.md"
            self.assertIn("云端内容", day_file.read_text(encoding="utf-8"))
            report_file = root / "AnalysisReports" / "Weekly" / "2024-05-27_to_2024-06-02.md"
            self.assertIn("周报内容", report_file.read_text(encoding="utf-8"))

            # 删除本地当天文件后 full_sync 应能从云端完整重建
            day_file.unlink()
            client.full_sync()
            self.assertIn("云端内容", day_file.read_text(encoding="utf-8"))
        finally:
            self._stop(pat, client)


class ProbeTest(ClientSyncE2ETestBase):
    def test_probe_connected(self):
        client, pat = self._new_client(self.device_a, _tmp_dir("cli-probe-"))
        try:
            res = client.probe()
            self.assertTrue(res["connected"])
            self.assertTrue(res["configured"])
            self.assertEqual("", res["error"])
        finally:
            self._stop(pat, client)

    def test_probe_offline_reports_classified_ssh_error(self):
        client, pat = self._new_client(self.device_a, _tmp_dir("cli-probe-off-"), online=False)
        try:
            res = client.probe()
            self.assertFalse(res["connected"])
            self.assertTrue(res["configured"])
            self.assertIn("连接被拒绝", res["error"])
        finally:
            self._stop(pat, client)

    def test_probe_unconfigured_reports_configured_false(self):
        def bad_provider():
            raise ConfigError("未填写 ssh.remote_dir")

        client = SyncClient(command_provider=bad_provider)
        res = client.probe()
        self.assertFalse(res["connected"])
        self.assertFalse(res["configured"])
        self.assertIn("remote_dir", res["error"])


class ReportPathTraversalAndDeltaTest(unittest.TestCase):
    def test_sync_reports_ignores_escaping_rel_but_writes_valid_rel(self):
        root = _tmp_dir("cli-trav-")
        base = root / "AnalysisReports"
        outside = root / "outside_evil.md"
        base.mkdir(parents=True, exist_ok=True)
        with patch.object(client_config, "load", return_value=_client_settings(root / "Records", base)):
            client = SyncClient(command_provider=lambda: (["true"], "ssh x", "ssh x"))
            client._call = lambda op, payload=None, **k: (
                {
                    "files": [
                        {"rel": "../outside_evil.md", "sha256": "a" * 64},
                        {"rel": "Weekly/ok.md", "sha256": "b" * 64},
                    ]
                }
                if op == "reports_list"
                else {"content": "# 内容\n"}
            )
            client.sync_reports()
        self.assertFalse(outside.exists())
        self.assertIn("内容", (base / "Weekly" / "ok.md").read_text(encoding="utf-8"))

    def test_apply_delta_writes_tombstone_and_keeps_time_order(self):
        root = _tmp_dir("cli-order-")
        records = root / "Records"
        records.mkdir(parents=True, exist_ok=True)
        with patch.object(
            client_config, "load", return_value=_client_settings(records, root / "A")
        ):
            journal.apply_delta(
                [{"entry_id": "200", "device_id": "MK8", "date": _TODAY, "ts": 200, "tag": "", "text": "晚"}],
                [],
            )
            journal.apply_delta(
                [{"entry_id": "100", "device_id": "MK8", "date": _TODAY, "ts": 100, "tag": "", "text": "早"}],
                [{"entry_id": "150", "date": _TODAY, "entry_ts": 150}],
            )
        content = (records / f"{_TODAY}.md").read_text(encoding="utf-8")
        self.assertLess(content.index("早"), content.index("myrecord-tombstone-time:150"))
        self.assertLess(content.index("myrecord-tombstone-time:150"), content.index("晚"))


if __name__ == "__main__":
    unittest.main()

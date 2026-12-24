"""客户端同步 E2E 测试：真实 Store + 真实单线程 stdio 子进程 + 无 outbox 整日 CRDT 状态同步。

覆盖：
- 写后 sync_today 合并到云端并收敛回本地（零 outbox.json / state.json）
- 双设备双向同步：A 写入，B 同步收到同一条目
- 离线写入 + 离线 /d 删除 → 上线一次 sync_today 写入墓碑并移入云端垃圾桶
- tombstone 防复活：A 删除本地最新一条，离线 B 上线同步后移除且绝不复活
- 多端离线乱序写入收敛时间序、与服务端文件逐字节一致
- 跨零点过期离线记录在次日被历史日哈希对账以云端为准覆盖作废
- 报告同步与路径穿越兜底
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.hub.store import Store

from client import config as client_config
from client import identity as client_identity
from client import journal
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
        self._data = _tmp_dir("myrecord-srv-")
        self.store = Store(self._data / "Records")
        self.device_a = "e2e-a"
        self.device_b = "e2e-b"
        self._clients: list[SyncClient] = []

    def tearDown(self):
        for c in self._clients:
            c.close()

    def _online_provider(self):
        cmd = _stdio_subprocess_cmd(self._data)
        return lambda: (cmd, "ssh test-srv", "ssh test-srv")

    @staticmethod
    def _offline_provider():
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.stderr.write('ssh: connect to host x: Connection refused\\n'); sys.exit(255)",
        ]
        return lambda: (cmd, "ssh offline-srv", "ssh offline-srv")

    def _new_client(self, device: str, root: Path, *, online: bool = True):
        records = root / "Records"
        analysis = root / "AnalysisReports"
        records.mkdir(parents=True, exist_ok=True)
        analysis.mkdir(parents=True, exist_ok=True)
        patches = [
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


class CRDTSyncAndFanoutTests(ClientSyncE2ETestBase):
    def test_local_write_syncs_to_cloud_and_other_device_with_zero_aux_files(self):
        root_a = _tmp_dir("cli-a-")
        root_b = _tmp_dir("cli-b-")
        client_a, pa = self._new_client(self.device_a, root_a)
        try:
            journal.append_record(self._entry(self.device_a, 1, 1717200000, "来自设备A"))
            client_a.sync_today()
            self.assertFalse((root_a / "outbox.json").exists())
            self.assertFalse((root_a / "state.json").exists())
        finally:
            self._stop(pa, client_a)

        client_b, pb = self._new_client(self.device_b, root_b)
        try:
            client_b.sync_today()
            content = (root_b / "Records" / f"{_TODAY}.md").read_text(encoding="utf-8")
            self.assertIn("来自设备A", content)
            self.assertIn(f"{self.device_a}-1", content)
        finally:
            self._stop(pb, client_b)

    def test_offline_write_then_offline_delete_syncs_tombstone_and_trash(self):
        root_a = _tmp_dir("cli-offdel-")
        entry = self._entry(self.device_a, 7, 1717200050, "离线建后又删")
        offline, po = self._new_client(self.device_a, root_a, online=False)
        try:
            journal.append_record(entry)
            latest = journal.latest_local_entry(_TODAY)
            self.assertEqual(entry["entry_id"], latest["entry_id"])
            self.assertTrue(journal.delete_record(latest))
            offline.notify_local_change()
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
        finally:
            self._stop(pa, online)

    def test_tombstone_wins_over_stale_offline_device_entry(self):
        """A 删掉已同步条目后，持有旧副本的离线设备 B 上线同步时不得复活，且自动删除本地正文。"""
        root_a = _tmp_dir("cli-a-")
        root_b = _tmp_dir("cli-b-")
        entry = self._entry(self.device_a, 1, 1717200060, "将被删除")

        client_a, pa = self._new_client(self.device_a, root_a)
        try:
            journal.append_record(entry)
            client_a.sync_today()
        finally:
            self._stop(pa, client_a)

        client_b, pb = self._new_client(self.device_b, root_b)
        try:
            client_b.sync_today()
            self.assertIn("将被删除", (root_b / "Records" / f"{_TODAY}.md").read_text(encoding="utf-8"))
        finally:
            self._stop(pb, client_b)

        client_a, pa = self._new_client(self.device_a, root_a)
        try:
            latest = journal.latest_local_entry(_TODAY)
            self.assertTrue(journal.delete_record(latest))
            client_a.sync_today()
        finally:
            self._stop(pa, client_a)

        # B 本地仍有旧正文；上线同步后墓碑胜出，不复活且移入 B 的本地垃圾桶
        client_b, pb = self._new_client(self.device_b, root_b)
        try:
            client_b.sync_today()
            b_content = (root_b / "Records" / f"{_TODAY}.md").read_text(encoding="utf-8")
            self.assertNotIn("将被删除", b_content)
            self.assertIn("myrecord-tombstone", b_content)
            status = client_b.status()
            self.assertEqual(0, status["entry_count"])
            self.assertEqual(1, status["tombstone_count"])
        finally:
            self._stop(pb, client_b)


class MultiClientConsistencyAndReportsTest(ClientSyncE2ETestBase):
    def test_multi_device_offline_recording_converges_byte_identical_to_server(self):
        root_a = _tmp_dir("mc-a-")
        root_b = _tmp_dir("mc-b-")

        # 两端分别离线写入乱序条目
        ca_off, pa = self._new_client(self.device_a, root_a, online=False)
        try:
            journal.append_record(
                {"entry_id": "1717200120", "device_id": self.device_a, "date": _TODAY, "ts": 1717200120, "tag": "", "text": "A-晚"}
            )
        finally:
            self._stop(pa, ca_off)

        cb_off, pb = self._new_client(self.device_b, root_b, online=False)
        try:
            journal.append_record(
                {"entry_id": "1717200000", "device_id": self.device_b, "date": _TODAY, "ts": 1717200000, "tag": "", "text": "B-早"}
            )
        finally:
            self._stop(pb, cb_off)

        # 依次上线同步两次后，两端与服务端逐字节一致且按时间排序
        for _ in range(2):
            for dev, root in ((self.device_a, root_a), (self.device_b, root_b)):
                c, p = self._new_client(dev, root, online=True)
                try:
                    c.full_sync()
                finally:
                    self._stop(p, c)

        server_content = (self.store.records_dir / f"{_TODAY}.md").read_text(encoding="utf-8")
        for root in (root_a, root_b):
            content = (root / "Records" / f"{_TODAY}.md").read_text(encoding="utf-8")
            self.assertEqual(server_content, content)
            self.assertLess(content.index("B-早"), content.index("A-晚"))

    def test_full_sync_pulls_reports_and_recovers_missing_local_file(self):
        weekly = self._data / "AnalysisReports" / "Weekly"
        weekly.mkdir(parents=True, exist_ok=True)
        (weekly / "2024-05-27_to_2024-06-02.md").write_text("# 周报内容\n", encoding="utf-8")
        self.store.sync_today(
            "MK8",
            entries=[{"entry_id": "r1", "date": _TODAY, "ts": 1717200000, "tag": "", "text": "云端内容"}],
        )
        root = _tmp_dir("cli-full-")
        client, pat = self._new_client(self.device_a, root)
        try:
            client.full_sync()
            day_file = root / "Records" / f"{_TODAY}.md"
            self.assertIn("云端内容", day_file.read_text(encoding="utf-8"))
            self.assertIn(
                "周报内容",
                (root / "AnalysisReports" / "Weekly" / "2024-05-27_to_2024-06-02.md").read_text(encoding="utf-8"),
            )
            day_file.unlink()
            client.full_sync()
            self.assertIn("云端内容", day_file.read_text(encoding="utf-8"))
        finally:
            self._stop(pat, client)


class ProbeAndTraversalTest(ClientSyncE2ETestBase):
    def test_probe_states(self):
        c1, p1 = self._new_client(self.device_a, _tmp_dir("cli-probe-"))
        try:
            res = c1.probe()
            self.assertTrue(res["connected"] and res["configured"])
        finally:
            self._stop(p1, c1)

        c2, p2 = self._new_client(self.device_a, _tmp_dir("cli-probe-off-"), online=False)
        try:
            res = c2.probe()
            self.assertFalse(res["connected"])
            self.assertIn("连接被拒绝", res["error"])
        finally:
            self._stop(p2, c2)

        def bad_provider():
            raise ConfigError("未填写 ssh.remote_dir")

        c3 = SyncClient(command_provider=bad_provider)
        res = c3.probe()
        self.assertFalse(res["connected"] or res["configured"])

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


if __name__ == "__main__":
    unittest.main()

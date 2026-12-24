"""server/hub/backup.py：纯 Python 标准库 tarfile 内置每周数据备份测试。"""

import datetime
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.hub import backup
from server.hub.atomic_write import atomic_write


class _FakeLock:
    def release(self):
        pass


class BackupSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "data"
        self.backup_dir = self.root / "backups"
        (self.data_dir / "Records").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "Records" / "2026-07-14.md").write_text(
            "# 2026-07-14\n内容\n", encoding="utf-8"
        )
        self.addCleanup(self.tmp.cleanup)
        self.lock_patch = patch(
            "server.hub.backup.FileLock.acquire", return_value=_FakeLock()
        )
        self.lock_patch.start()
        self.addCleanup(self.lock_patch.stop)

    def _state(self):
        path = self.data_dir / ".backup-state.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    def _write_state(self, last_backup_at: str):
        atomic_write(
            self.data_dir / ".backup-state.json",
            json.dumps({"last_backup_at": last_backup_at}, ensure_ascii=False),
        )

    def test_create_backup_writes_valid_tar_gz_and_prunes_old_archives(self):
        t0 = datetime.datetime(2026, 7, 1, 0, 0, 0)
        created = []
        for idx in range(4):
            archive = backup.create_backup(
                self.data_dir,
                self.backup_dir,
                keep=2,
                now=t0 + datetime.timedelta(seconds=idx),
            )
            # 区分 mtime，确保保留最新的 2 份
            ts = 1_700_000_000 + idx * 10
            os.utime(archive, (ts, ts))
            created.append(archive)

        remaining = sorted(self.backup_dir.glob("MyRecord-data-*.tar.gz"))
        self.assertEqual(2, len(remaining))
        self.assertEqual([created[-2], created[-1]], remaining)
        with tarfile.open(remaining[-1], "r:gz") as tar:
            names = tar.getnames()
        self.assertIn("data/Records/2026-07-14.md", names)

    def test_create_backup_skips_nested_backup_dir_to_avoid_self_inclusion(self):
        nested = self.data_dir / "nested_backups"
        archive = backup.create_backup(self.data_dir, nested, keep=3)
        with tarfile.open(archive, "r:gz") as tar:
            names = tar.getnames()
        self.assertIn("data/Records/2026-07-14.md", names)
        self.assertFalse(any("nested_backups" in n for n in names))

    def test_create_backup_raises_when_data_dir_missing(self):
        with self.assertRaises(FileNotFoundError):
            backup.create_backup(self.root / "missing", self.backup_dir)

    def test_due_when_never_backed_up_creates_archive_and_records_time(self):
        backup.run_backup_if_due(self.data_dir, self.backup_dir)
        archives = list(self.backup_dir.glob("MyRecord-data-*.tar.gz"))
        self.assertEqual(1, len(archives))
        self.assertTrue(self._state()["last_backup_at"])
        self.assertNotIn("last_error", self._state())

    def test_not_due_within_interval(self):
        self._write_state(datetime.datetime.now().isoformat(timespec="seconds"))
        with patch("server.hub.backup.create_backup") as create:
            backup.run_backup_if_due(self.data_dir, self.backup_dir)
        create.assert_not_called()

    def test_due_after_interval(self):
        old = datetime.datetime.now() - datetime.timedelta(days=8)
        self._write_state(old.isoformat(timespec="seconds"))
        backup.run_backup_if_due(self.data_dir, self.backup_dir)
        self.assertEqual(1, len(list(self.backup_dir.glob("MyRecord-data-*.tar.gz"))))
        self.assertTrue(self._state()["last_backup_at"])

    def test_failure_records_last_error_without_updating_time(self):
        with patch("server.hub.backup.create_backup", side_effect=OSError("disk full")):
            backup.run_backup_if_due(self.data_dir, self.backup_dir)
        state = self._state()
        self.assertNotIn("last_backup_at", state)
        self.assertEqual("disk full", state["last_error"])


if __name__ == "__main__":
    unittest.main()

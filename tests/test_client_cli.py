"""客户端 CLI 调度测试（统一 6 个命令：/v /c /h /d /name /status）。"""

import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from client import cli as cli_app
from client import config as client_config
from client import identity as client_identity
from client import journal as client_journal
from client import sync as client_sync
from client.sync import ConfigError, SyncClient


class ClientCLIHelpTests(unittest.TestCase):
    def test_help_catalogues_six_commands_only(self):
        text = cli_app._help_text()
        for command in ("/v", "/c", "/h", "/d", "/name", "/status"):
            self.assertIn(command, text)
        for removed in ("/retry", "/model", "/sync"):
            self.assertNotIn(removed, text)


class ClientCLIUnconfiguredOfflineTests(unittest.TestCase):
    """本地优先：未配置 SSH 时仍能本地记录，push 静默失败并留离线队列。"""

    def test_plain_input_records_locally_without_ssh_config(self):
        root = Path(tempfile.mkdtemp(prefix="cli-nossh-"))
        records = root / "Records"  # 故意不预创建
        today = cli_app.today_utc8()
        entry = {
            "entry_id": "e-fresh-1",
            "device_id": "desk-01",
            "date": today,
            "ts": 5,
            "tag": "",
            "text": "首次本地记录",
        }
        with patch.object(client_sync, "_state_path", return_value=root / "state.json"), patch.object(
            client_sync, "_outbox_path", return_value=root / "outbox.json"
        ), patch.object(
            client_config,
            "load",
            return_value={
                "client": {
                    "ssh": {
                        "mode": "config",
                        "remote_dir": "",
                        "config": {"host": ""},
                        "direct": {"host": "", "port": 22, "user": "", "identity": ""},
                    },
                    "device_name": "desk-01",
                    "records_dir": records,
                    "analysis_dir": root / "AnalysisReports",
                }
            },
        ):
            client = SyncClient()
            client_journal.append_record(entry)
            client.push_new(entry)

            day = (records / f"{today}.md").read_text(encoding="utf-8")
            self.assertIn("首次本地记录", day)
            self.assertIn("e-fresh-1", day)

        outbox = json.loads((root / "outbox.json").read_text(encoding="utf-8"))
        self.assertEqual(1, len(outbox["entries"]))


class ClientCLIPlainInputTests(unittest.TestCase):
    def test_plain_input_builds_entry_and_writes_and_enqueues(self):
        with patch.object(cli_app, "journal") as journal, patch.object(
            client_identity, "make_entry_id"
        ) as make_entry_id, patch.object(client_identity, "device_name") as device_name:
            make_entry_id.return_value = "e2e-a-1"
            device_name.return_value = "e2e-a"
            journal.append_record = Mock()

            client = Mock()
            cli_app._write_record(client, "普通记录")

            entry = client.enqueue.call_args.args[0]
            self.assertEqual("e2e-a-1", entry["entry_id"])
            self.assertEqual("e2e-a", entry["device_id"])
            self.assertEqual("普通记录", entry["text"])
            self.assertGreaterEqual(entry["ts"], 10_000_000_000)
            journal.append_record.assert_called_once_with(entry)
            client.push_new.assert_not_called()


class ClientCLICommandRoutingTests(unittest.TestCase):
    def test_dispatch_routes_known_commands_and_closes_client(self):
        with patch.object(cli_app, "SyncClient") as SyncClientMock, patch.object(
            cli_app, "journal"
        ) as journal, patch.object(cli_app, "clear_screen") as clear, patch.object(
            cli_app, "show_day"
        ) as show_day, patch.object(cli_app, "threading"):
            journal.append_record = Mock()
            journal.latest_local_entry.return_value = {
                "entry_id": "e-1",
                "date": cli_app.today_utc8(),
                "ts": 100,
                "text": "x",
            }
            journal.delete_record.return_value = True
            client = Mock()
            client.target_label = "ssh mybox"
            client.probe.return_value = {
                "connected": True,
                "configured": True,
                "target": "ssh mybox",
                "error": "",
            }
            client.status.return_value = {
                "entry_count": 2,
                "tombstone_count": 1,
                "ai": {"model": "deepseek-chat"},
                "automation": {},
            }
            SyncClientMock.return_value = client

            with patch(
                "builtins.input",
                side_effect=["/c", "/h", "/v", "/d", "/status", EOFError],
            ), patch("sys.stdin.isatty", return_value=False):
                rc = cli_app.run_interactive()

            self.assertEqual(0, rc)
            clear.assert_called_once()
            show_day.assert_called_once()
            client.full_sync.assert_called_once()
            client.enqueue_delete.assert_called_once()
            client.status.assert_called_once()
            client.close.assert_called_once()
            journal.append_record.assert_not_called()

    def test_removed_commands_are_unknown_and_not_written(self):
        with patch.object(cli_app, "SyncClient") as SyncClientMock, patch.object(
            cli_app, "journal"
        ) as journal, patch.object(cli_app, "threading"):
            journal.append_record = Mock()
            client = Mock()
            client.target_label = "ssh mybox"
            client.probe.return_value = {
                "connected": False,
                "configured": False,
                "target": "",
                "error": "未配置",
            }
            SyncClientMock.return_value = client

            with patch(
                "builtins.input",
                side_effect=["/retry", "/model", "/statuss", EOFError],
            ), patch("sys.stdin.isatty", return_value=False):
                cli_app.run_interactive()

            journal.append_record.assert_not_called()

    def test_non_leading_slash_is_written_as_record(self):
        with patch.object(cli_app, "SyncClient") as SyncClientMock, patch.object(
            cli_app, "journal"
        ) as journal, patch.object(cli_app, "threading"):
            journal.append_record = Mock()
            client = Mock()
            client.target_label = "ssh mybox"
            client.probe.return_value = {
                "connected": False,
                "configured": False,
                "target": "",
                "error": "未配置",
            }
            SyncClientMock.return_value = client

            with patch(
                "builtins.input", side_effect=["我在公司 / 写代码", EOFError]
            ), patch("sys.stdin.isatty", return_value=False):
                cli_app.run_interactive()

            journal.append_record.assert_called_once()


class ClientCLIRenderAndDateTests(unittest.TestCase):
    def test_render_day_markdown_converts_summary_and_strips_markers(self):
        text = (
            "# 2026-08-16\n\n<summary>\n今日总结\n</summary>\n\n"
            "---\n## 原始记录流\n\n"
            "<!-- myrecord-time:e1 -->\n<!-- myrecord-device:MK8 -->\n"
            "**20:33 [MK8]:** 今天去了公园。\n"
        )
        rendered = cli_app._render_day_markdown(text)
        self.assertNotIn("<!--", rendered)
        self.assertIn("> 今日总结", rendered)
        self.assertIn("**20:33 [MK8]:** 今天去了公园。", rendered)

    def test_resolve_date_variants(self):
        today = datetime.date.fromisoformat(cli_app.today_utc8())
        yesterday = (today - datetime.timedelta(days=1)).isoformat()
        self.assertEqual(today.isoformat(), cli_app.resolve_date(""))
        self.assertEqual(yesterday, cli_app.resolve_date("昨天"))
        self.assertEqual(yesterday, cli_app.resolve_date("-1"))
        self.assertEqual("2024-01-02", cli_app.resolve_date("2024-01-02"))
        self.assertEqual("", cli_app.resolve_date("xyz"))


if __name__ == "__main__":
    unittest.main()

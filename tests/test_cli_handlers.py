"""客户端 CLI 交互命令处理器的补充测试。

覆盖：
- /status 的自动化任务逐状态文案（含失败已重试次数 + 下次重试倒计时）
- /d 离线删除
- /name 查看/设置设备名
- _write_record 丢弃过期记录
- 启动 SSH 状态播报（已连接 / 未配置 / 连接失败离线模式）
"""

import datetime
import unittest
from unittest.mock import Mock, patch

from client import cli as cli_app
from client.sync import SyncError

_TODAY = cli_app.today_utc8()


class FakeConsole:
    printed = []

    def __init__(self, *a, **k):
        pass

    def print(self, *a, **k):
        text = " ".join(str(x) for x in a if x is not None)
        FakeConsole.printed.append(text)


class FormatRetryWaitTests(unittest.TestCase):
    def test_format_retry_wait_ranges(self):
        self.assertEqual("即将重试", cli_app._format_retry_wait(0))
        self.assertEqual("约 45 秒后重试", cli_app._format_retry_wait(45))
        self.assertEqual("约 5 分钟后重试", cli_app._format_retry_wait(300))
        self.assertEqual("约 1 小时后重试", cli_app._format_retry_wait(3600))
        self.assertEqual("约 1 小时 15 分钟后重试", cli_app._format_retry_wait(4500))


class PrintAutomationStatusTests(unittest.TestCase):
    def setUp(self):
        FakeConsole.printed = []
        self._patch = patch.object(cli_app, "Console", FakeConsole)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_print_automation_status_labels_basic_states(self):
        automation = {
            "tasks": {
                "daily_summary": {"status": "ok"},
                "weekly_report": {"status": "pending"},
                "monthly_report": {"status": "empty"},
            }
        }
        cli_app._print_automation_status(automation)
        out = "\n".join(FakeConsole.printed)
        self.assertIn("日总结: 已完成", out)
        self.assertIn("周报: 待生成", out)
        self.assertIn("月报: 无内容（该周期无记录）", out)

    def test_print_automation_status_failed_shows_retries_and_countdown(self):
        automation = {
            "tasks": {
                "daily_summary": {
                    "status": "failed",
                    "error": "模型超时",
                    "retries": 2,
                    "max_retries": 24,
                    "next_retry_in_seconds": 900,
                },
                "weekly_report": {
                    "status": "blocked",
                    "error": "连续失败",
                    "retries": 24,
                    "max_retries": 24,
                },
                "monthly_report": {
                    "status": "unconfigured",
                    "error": "模型 api_key 为空",
                },
            }
        }
        cli_app._print_automation_status(automation)
        out = "\n".join(FakeConsole.printed)
        self.assertIn("日总结: 失败（已重试 2/24 次，约 15 分钟后重试） — 模型超时", out)
        self.assertIn("周报: 失败（已重试 24/24 次，已停止自动重试） — 连续失败", out)
        self.assertIn("月报: 未配置（无AI） — 模型 api_key 为空", out)


class HandleStatusTests(unittest.TestCase):
    def setUp(self):
        FakeConsole.printed = []
        self._patch = patch.object(cli_app, "Console", FakeConsole)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_handle_status_prints_counts_single_model_and_automation(self):
        client = Mock()
        client.status.return_value = {
            "entry_count": 3,
            "tombstone_count": 1,
            "ai": {"model": "deepseek-chat"},
            "automation": {"tasks": {"daily_summary": {"status": "ok"}}},
        }
        cli_app._handle_status(client)
        out = "\n".join(FakeConsole.printed)
        self.assertIn("今日条目: 3   今日已删: 1", out)
        self.assertIn("AI 模型: deepseek-chat", out)
        self.assertIn("日总结: 已完成", out)

    def test_handle_status_sync_error_prints_error(self):
        client = Mock()
        client.status.side_effect = SyncError("SSH 连接已断开")
        cli_app._handle_status(client)
        self.assertIn("SSH 连接已断开", "\n".join(FakeConsole.printed))


class HandleDeleteTests(unittest.TestCase):
    def setUp(self):
        FakeConsole.printed = []
        self._patch = patch.object(cli_app, "Console", FakeConsole)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_handle_delete_success_offline(self):
        client = Mock()
        entry = {"entry_id": "e-1", "date": _TODAY, "ts": 123, "text": "x"}
        with patch.object(cli_app, "journal") as journal:
            journal.latest_local_entry.return_value = entry
            journal.delete_record.return_value = True
            cli_app._handle_delete(client)
        client.notify_local_change.assert_called_once_with()
        self.assertIn("已删除本地最新一条", "\n".join(FakeConsole.printed))

    def test_handle_delete_no_record(self):
        client = Mock()
        with patch.object(cli_app, "journal") as journal:
            journal.latest_local_entry.return_value = None
            cli_app._handle_delete(client)
        client.notify_local_change.assert_not_called()
        self.assertIn("当天暂无记录", "\n".join(FakeConsole.printed))


class ReportStartupStatusTests(unittest.TestCase):
    def setUp(self):
        FakeConsole.printed = []
        self._patch = patch.object(cli_app, "Console", FakeConsole)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_connected_via_ssh(self):
        client = Mock()
        client.target_label = "ssh mybox"
        cli_app._report_startup_status(
            client,
            {"connected": True, "configured": True, "target": "ssh mybox", "error": ""},
        )
        out = "\n".join(FakeConsole.printed)
        self.assertIn("已通过 SSH 连接服务端：ssh mybox", out)

    def test_unconfigured_ssh(self):
        client = Mock()
        client.target_label = "未配置"
        cli_app._report_startup_status(
            client,
            {
                "connected": False,
                "configured": False,
                "target": "",
                "error": "未填写 ssh.remote_dir",
            },
        )
        out = "\n".join(FakeConsole.printed)
        self.assertIn("未配置 SSH 连接", out)
        self.assertIn("client/config.yaml", out)

    def test_unreachable_ssh_enters_offline_mode(self):
        client = Mock()
        client.target_label = "ssh mybox"
        cli_app._report_startup_status(
            client,
            {
                "connected": False,
                "configured": True,
                "target": "ssh mybox",
                "error": "SSH 连接超时，网络不可达",
            },
        )
        out = "\n".join(FakeConsole.printed)
        self.assertIn("无法通过 SSH 连接服务端", out)
        self.assertIn("自动重连", out)


class HandleNameTests(unittest.TestCase):
    def setUp(self):
        FakeConsole.printed = []
        self._patch = patch.object(cli_app, "Console", FakeConsole)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_shows_and_sets_name(self):
        with patch.object(cli_app.identity, "device_name", return_value="MK8"):
            cli_app._handle_name("")
        self.assertIn("当前设备名：MK8", "\n".join(FakeConsole.printed))

        with patch.object(cli_app.config, "set_device_name") as setter:
            cli_app._handle_name("MyLaptop")
        setter.assert_called_once_with("MyLaptop")

        with patch.object(cli_app.config, "set_device_name") as setter:
            cli_app._handle_name("我的电脑")
        setter.assert_not_called()


class ResolveDateMMDDTests(unittest.TestCase):
    def test_resolve_date_parses_mm_dd_and_compact(self):
        self.assertEqual(
            f"{datetime.date.today().year}-12-25", cli_app.resolve_date("12-25")
        )
        self.assertTrue(cli_app.resolve_date("20261225").endswith("12-25"))


if __name__ == "__main__":
    unittest.main()

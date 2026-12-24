"""自动任务调度单元测试（单循环文件判定 + 固定 24 次阶梯退避重试，不触发真实 AI/网络）。"""

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.ai import automation
from server.ai.reports import REPORT_BUSY_MESSAGE


class AutomationBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.records_dir = self.root / "Records"
        self.analysis_dir = self.root / "AnalysisReports"
        self.records_dir.mkdir(parents=True, exist_ok=True)
        self.analysis_dir.mkdir(parents=True, exist_ok=True)
        self.raw_config = {
            "automation": {
                "enabled": True,
                "daily_summary": True,
                "weekly_report": True,
                "monthly_report": True,
            },
            "model": {
                "name": "mock",
                "model_id": "mock-id",
                "api_url": "https://example.test/v1",
                "json_mode": False,
                "api_key": "secret",
            },
        }
        self._orig_dt = automation.datetime.datetime
        AutomationBase._FixedDateTime._now = datetime.datetime(2026, 7, 15, 10, 0)  # 周三
        automation.datetime.datetime = AutomationBase._FixedDateTime

    def tearDown(self):
        automation.datetime.datetime = self._orig_dt
        self.tmp.cleanup()

    class _FixedDateTime(datetime.datetime):
        _now = datetime.datetime(2026, 7, 15, 10, 0)

        @classmethod
        def now(cls, tz=None):
            return cls._now

    @staticmethod
    def _now() -> datetime.datetime:
        return AutomationBase._FixedDateTime._now

    @classmethod
    def _set_now(cls, value: datetime.datetime):
        cls._FixedDateTime._now = value

    def _diary(self, date: str, summary: str = "暂无今日总结。") -> Path:
        path = self.records_dir / f"{date}.md"
        path.write_text(
            f"# {date}\n\n<summary>\n{summary}\n</summary>\n\n---\n\n**09:00:** 内容",
            encoding="utf-8",
        )
        return path

    def _run(self):
        automation.run_due_automatic_tasks(
            records_dir=self.records_dir,
            analysis_dir=self.analysis_dir,
            raw_config=self.raw_config,
        )

    def _snapshot(self) -> dict:
        return automation.automation_status_snapshot(
            self.analysis_dir,
            records_dir=self.records_dir,
            raw_config=self.raw_config,
        )


class PeriodAndFileStateTests(AutomationBase):
    def test_targets_compute_yesterday_last_week_last_month(self):
        now = self._now()
        self.assertEqual({"start": "2026-07-14", "end": "2026-07-14"}, automation._task_target("daily_summary", now))
        self.assertEqual({"start": "2026-07-06", "end": "2026-07-12"}, automation._task_target("weekly_report", now))
        self.assertEqual({"start": "2026-06-01", "end": "2026-06-30"}, automation._task_target("monthly_report", now))

    def test_live_status_snapshot_derives_empty_pending_ok_unconfigured_from_disk(self):
        snap = self._snapshot()
        self.assertEqual("empty", snap["tasks"]["daily_summary"]["status"])
        self.assertEqual("empty", snap["tasks"]["weekly_report"]["status"])
        self.assertEqual("empty", snap["tasks"]["monthly_report"]["status"])

        self._diary("2026-07-14", "暂无今日总结。")
        self.assertEqual("pending", self._snapshot()["tasks"]["daily_summary"]["status"])

        self._diary("2026-07-14", "已完成")
        self.assertEqual("ok", self._snapshot()["tasks"]["daily_summary"]["status"])

        self._diary("2026-07-08")
        self.raw_config["model"]["api_key"] = ""
        weekly = self._snapshot()["tasks"]["weekly_report"]
        self.assertEqual("unconfigured", weekly["status"])
        self.assertIn("api_key", weekly["error"])

    def test_purge_empty_placeholder_days_skips_trash_and_real_diaries(self):
        real = self.records_dir / "2026-07-14.md"
        real.write_text(
            "# 2026-07-14\n\n<summary>\n暂无今日总结。\n</summary>\n\n---\n"
            "## 原始记录流\n\n<!-- myrecord-time:100 -->\n**09:00:** 有内容\n",
            encoding="utf-8",
        )
        placeholder = self.records_dir / "2026-07-08.md"
        placeholder.write_text(
            "# 2026-07-08\n\n<summary>\n暂无今日总结。\n</summary>\n\n---\n"
            "## 原始记录流\n\n（当日暂无记录）\n",
            encoding="utf-8",
        )
        trash = self.records_dir / "trash.md"
        trash.write_text("", encoding="utf-8")

        automation.purge_empty_placeholder_days(records_dir=self.records_dir)
        self.assertTrue(real.exists())
        self.assertTrue(trash.exists())
        self.assertFalse(placeholder.exists())


class SteppedBackoffAndLifecycleTests(AutomationBase):
    """固定阶梯退避：1m → 5m → 15m → 30m → 60m×20，共 24 次重试、跨度 20h51m (>20h)。"""

    def test_backoff_schedule_properties(self):
        self.assertEqual(24, automation.MAX_RETRIES)
        self.assertEqual((1, 5, 15, 30), automation.RETRY_BACKOFF_MINUTES[:4])
        self.assertEqual(60, max(automation.RETRY_BACKOFF_MINUTES))
        self.assertEqual(1251, sum(automation.RETRY_BACKOFF_MINUTES))

    def test_failures_follow_escalating_intervals_until_blocked(self):
        rec = None
        now = self._now()
        for idx, delay in enumerate(automation.RETRY_BACKOFF_MINUTES):
            rec = automation._record_failure(rec, "daily_summary", f"err-{idx}", now, "2026-07-14|2026-07-14")
            self.assertEqual("failed", rec["status"])
            self.assertEqual(idx, rec["retries"])
            self.assertEqual(automation.MAX_RETRIES, rec["max_retries"])
            expected_at = now + datetime.timedelta(minutes=delay)
            self.assertEqual(expected_at, datetime.datetime.fromisoformat(rec["next_retry_at"]))
            now = expected_at

        rec = automation._record_failure(rec, "daily_summary", "final", now, "2026-07-14|2026-07-14")
        self.assertEqual("blocked", rec["status"])
        self.assertEqual(automation.MAX_RETRIES, rec["retries"])
        self.assertEqual("", rec["next_retry_at"])

    def test_failed_generation_waits_for_backoff_and_reports_countdown(self):
        self._diary("2026-07-14")
        with patch.object(automation, "_run_generation", return_value=("模型超时", False)) as gen:
            self._run()
        gen.assert_called_once()
        first_retry = self._now() + datetime.timedelta(minutes=1)

        # 20 秒后：未到期不重试，且 /status 返回剩余 40 秒
        self._set_now(self._now() + datetime.timedelta(seconds=20))
        daily = self._snapshot()["tasks"]["daily_summary"]
        self.assertEqual("failed", daily["status"])
        self.assertEqual(0, daily["retries"])
        self.assertEqual(40, daily["next_retry_in_seconds"])
        with patch.object(automation, "_run_generation", side_effect=AssertionError("不应生成")):
            self._run()

        # 到 1 分钟：第 1 次重试失败后退避到 5 分钟
        self._set_now(first_retry)
        with patch.object(automation, "_run_generation", return_value=("仍失败", False)):
            self._run()
        daily = self._snapshot()["tasks"]["daily_summary"]
        self.assertEqual(1, daily["retries"])
        self.assertEqual(300, daily["next_retry_in_seconds"])

    def test_long_running_failure_schedules_backoff_from_finish_time(self):
        self._diary("2026-07-14")
        start_time = self._now()

        def slow_fail(*_args):
            self._set_now(start_time + datetime.timedelta(minutes=5))
            return "网络异常: read timed out", False

        with patch.object(automation, "_run_generation", side_effect=slow_fail):
            self._run()

        daily = self._snapshot()["tasks"]["daily_summary"]
        self.assertEqual("failed", daily["status"])
        self.assertEqual(
            automation._now_text(start_time + datetime.timedelta(minutes=6)),
            daily["next_retry_at"],
        )

    def test_busy_lock_defers_without_consuming_retries(self):
        self._diary("2026-07-14")
        with patch.object(automation, "_run_generation", return_value=(REPORT_BUSY_MESSAGE, False)):
            self._run()
        daily = self._snapshot()["tasks"]["daily_summary"]
        self.assertEqual("pending", daily["status"])
        self.assertEqual(0, daily["retries"])

    def test_clear_stale_running_recovers_after_daemon_restart(self):
        self._diary("2026-07-14")
        automation._save_state(
            self.analysis_dir,
            {
                "tasks": {
                    "daily_summary": {
                        "status": "running",
                        "target_key": "2026-07-14|2026-07-14",
                    }
                }
            },
        )
        # 重启前仍处于 running：不重复并发启动
        with patch.object(automation, "_run_generation", side_effect=AssertionError("运行中不应重入")):
            self._run()
        self.assertEqual("running", self._snapshot()["tasks"]["daily_summary"]["status"])

        # 守护进程启动时调用 clear_stale_running → 立即恢复为 pending 并可重新执行
        automation.clear_stale_running(analysis_dir=self.analysis_dir)
        self.assertEqual("pending", self._snapshot()["tasks"]["daily_summary"]["status"])

        def write_ok(task, target, model, rec_dir, ana_dir):
            self._diary("2026-07-14", "已生成")
            return "已生成", True

        with patch.object(automation, "_run_generation", side_effect=write_ok) as gen:
            self._run()
        gen.assert_called_once()
        self.assertEqual("ok", self._snapshot()["tasks"]["daily_summary"]["status"])

    def test_blocked_and_period_rollover_and_disabled_automation(self):
        self._diary("2026-07-14")
        automation._save_state(
            self.analysis_dir,
            {
                "tasks": {
                    "daily_summary": {
                        "status": "blocked",
                        "attempts": 25,
                        "retries": 24,
                        "max_retries": 24,
                        "error": "exhausted",
                        "target_key": "2026-07-14|2026-07-14",
                    }
                }
            },
        )
        with patch.object(automation, "_run_generation", side_effect=AssertionError("blocked 不应生成")):
            self._run()
        self.assertEqual("blocked", self._snapshot()["tasks"]["daily_summary"]["status"])

        # 跨天滚动：旧周期 blocked 自动丢弃，新周期可正常执行
        self._set_now(datetime.datetime(2026, 7, 16, 10, 0))
        self._diary("2026-07-15")
        self.assertEqual("pending", self._snapshot()["tasks"]["daily_summary"]["status"])

        # 关闭自动任务开关：不写状态且不执行
        self.raw_config["automation"] = {"enabled": False}
        with patch.object(automation, "_run_generation", side_effect=AssertionError("已关闭")):
            self._run()
        self.assertEqual({}, self._snapshot()["tasks"])


if __name__ == "__main__":
    unittest.main()

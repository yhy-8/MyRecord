"""自动任务调度单元测试（不触发真实 AI/网络）。

覆盖固定阶梯退避机制：每 15 分钟缺失检测、60 秒调度粒度、固定 24 次退避重试
（1分 → 5分 → 15分 → 30分 → 之后每 1 小时，总跨度 20 小时 51 分钟 > 20 小时）、
status 快照返回已重试次数与距下次重试剩余秒数、跨周期丢弃旧失败状态。
"""

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.ai import settings
from server.ai.analysis import automation


class AutomationBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.original_diary = settings.DIARY_DIR
        self.original_analysis = settings.ANALYSIS_DIR
        self.original_config = settings.CONFIG
        self.original_run_generation = automation._run_generation
        self.original_dt_class = automation.datetime.datetime
        settings.DIARY_DIR = self.root / "Records"
        settings.ANALYSIS_DIR = self.root / "AnalysisReports"
        settings.DIARY_DIR.mkdir(parents=True, exist_ok=True)
        settings.ANALYSIS_DIR.mkdir(parents=True, exist_ok=True)
        settings.CONFIG = {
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
                "temperature": 0.2,
                "api_key": "secret",
            },
        }
        AutomationBase._FixedDateTime._now = datetime.datetime(2026, 7, 15, 10, 0)  # 周三
        automation.datetime.datetime = AutomationBase._FixedDateTime

    def tearDown(self):
        automation.datetime.datetime = self.original_dt_class
        settings.DIARY_DIR = self.original_diary
        settings.ANALYSIS_DIR = self.original_analysis
        settings.CONFIG = self.original_config
        automation._run_generation = self.original_run_generation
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

    @staticmethod
    def _state() -> dict:
        return {}

    @staticmethod
    def _record(state: dict, task: str) -> dict:
        return state.setdefault("tasks", {}).setdefault(task, {})

    def _diary(self, date: str, summary: str = "暂无今日总结。") -> Path:
        path = settings.DIARY_DIR / f"{date}.md"
        path.write_text(
            f"# {date}\n\n<summary>\n{summary}\n</summary>\n\n---\n\n**09:00:** 内容",
            encoding="utf-8",
        )
        return path


class PeriodTargetTests(AutomationBase):
    def test_latest_week_period_is_previous_complete_week(self):
        start, end = automation._latest_week_period(datetime.date(2026, 7, 15))
        self.assertEqual("2026-07-06", start.isoformat())
        self.assertEqual("2026-07-12", end.isoformat())

    def test_latest_month_period_is_previous_complete_month(self):
        start, end = automation._latest_month_period(datetime.date(2026, 7, 15))
        self.assertEqual("2026-06-01", start.isoformat())
        self.assertEqual("2026-06-30", end.isoformat())

    def test_default_target_computes_missing_period_by_current_time(self):
        now = self._now()
        self.assertEqual(
            {"start": "2026-07-14", "end": "2026-07-14"},
            automation._default_task_target("daily_summary", now),
        )
        self.assertEqual(
            {"start": "2026-07-06", "end": "2026-07-12"},
            automation._default_task_target("weekly_report", now),
        )
        self.assertEqual(
            {"start": "2026-06-01", "end": "2026-06-30"},
            automation._default_task_target("monthly_report", now),
        )


class MissingDetectionTests(AutomationBase):
    def test_daily_summary_missing_depends_on_file_and_summary(self):
        now = self._now()
        self.assertFalse(automation._task_missing("daily_summary", now))
        self._diary("2026-07-14", "暂无今日总结。")
        self.assertTrue(automation._task_missing("daily_summary", now))
        self._diary("2026-07-14", "已完成")
        self.assertFalse(automation._task_missing("daily_summary", now))

    def test_daily_summary_missing_when_summary_region_absent(self):
        now = self._now()
        path = settings.DIARY_DIR / "2026-07-14.md"
        path.write_text("# 2026-07-14\n\n**09:00:** 内容", encoding="utf-8")
        self.assertTrue(automation._task_missing("daily_summary", now))

    def test_weekly_monthly_missing_depends_on_period_and_report_file(self):
        now = self._now()
        self.assertFalse(automation._task_missing("weekly_report", now))
        self._diary("2026-07-08")
        self.assertTrue(automation._task_missing("weekly_report", now))
        report = settings.ANALYSIS_DIR / "Weekly" / "2026-07-06_to_2026-07-12.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("# 周报", encoding="utf-8")
        self.assertFalse(automation._task_missing("weekly_report", now))

        self.assertFalse(automation._task_missing("monthly_report", now))
        self._diary("2026-06-10")
        self.assertTrue(automation._task_missing("monthly_report", now))

    def test_empty_day_without_file_is_empty_not_missing(self):
        now = self._now()
        self.assertEqual("empty", automation._task_state("daily_summary", now))
        self.assertFalse(automation._task_missing("daily_summary", now))

    def test_period_with_only_placeholder_is_empty_after_purge(self):
        now = self._now()
        path = settings.DIARY_DIR / "2026-07-08.md"
        path.write_text(
            "# 2026-07-08\n\n<summary>\n暂无今日总结。\n</summary>\n\n---\n"
            "## 原始记录流\n\n（当日暂无记录）\n",
            encoding="utf-8",
        )
        self.assertEqual("missing", automation._task_state("weekly_report", now))
        automation._purge_empty_placeholder_days()
        self.assertFalse(path.exists())
        self.assertEqual("empty", automation._task_state("weekly_report", now))
        self.assertEqual("empty", automation._task_state("monthly_report", now))

    def test_purge_empty_placeholder_days_removes_placeholder_only(self):
        real = settings.DIARY_DIR / "2026-07-14.md"
        real.write_text(
            "# 2026-07-14\n\n<summary>\n暂无今日总结。\n</summary>\n\n---\n"
            "## 原始记录流\n\n<!-- myrecord-time:100 -->\n**09:00:** 有内容\n",
            encoding="utf-8",
        )
        placeholder = settings.DIARY_DIR / "2026-07-08.md"
        placeholder.write_text(
            "# 2026-07-08\n\n<summary>\n暂无今日总结。\n</summary>\n\n---\n"
            "## 原始记录流\n\n（当日暂无记录）\n",
            encoding="utf-8",
        )
        trash = settings.DIARY_DIR / "trash.md"
        trash.write_text("", encoding="utf-8")
        automation._purge_empty_placeholder_days()
        self.assertTrue(real.exists())
        self.assertTrue(trash.exists())
        self.assertFalse(placeholder.exists())

    def test_scan_marks_newly_missing_as_due_and_empty_period_as_empty(self):
        state = self._state()
        now = self._now()
        self._diary("2026-07-14")
        automation._scan_missing(state, now, settings.CONFIG["automation"])
        daily = self._record(state, "daily_summary")
        self.assertEqual("pending", daily["status"])
        self.assertTrue(automation._retry_due(daily, now))
        self.assertEqual("empty", self._record(state, "weekly_report")["status"])
        self.assertEqual("empty", self._record(state, "monthly_report")["status"])
        self._diary("2026-07-08")
        report = settings.ANALYSIS_DIR / "Weekly" / "2026-07-06_to_2026-07-12.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("# 周报", encoding="utf-8")
        automation._scan_missing(state, now, settings.CONFIG["automation"])
        self.assertEqual("ok", self._record(state, "weekly_report")["status"])


class SteppedBackoffTests(AutomationBase):
    """固定阶梯退避：1m → 5m → 15m → 30m → 60m×20，总计 24 次重试、跨度 20h51m (>20h)。"""

    def test_backoff_schedule_properties(self):
        self.assertEqual(24, automation.MAX_RETRIES)
        self.assertEqual((1, 5, 15, 30), automation.RETRY_BACKOFF_MINUTES[:4])
        self.assertEqual(60, max(automation.RETRY_BACKOFF_MINUTES))
        self.assertGreaterEqual(sum(automation.RETRY_BACKOFF_MINUTES), 20 * 60)
        self.assertEqual(1251, sum(automation.RETRY_BACKOFF_MINUTES))

    def test_failures_follow_escalating_intervals_until_blocked(self):
        record = {"status": "pending", "attempts": 0, "error": "", "next_retry_at": ""}
        now = self._now()
        expected_delays = list(automation.RETRY_BACKOFF_MINUTES)

        for idx, delay in enumerate(expected_delays):
            automation._mark_failure(record, "daily_summary", f"err-{idx}", now)
            self.assertEqual("failed", record["status"])
            self.assertEqual(idx, record["retries"])
            self.assertEqual(automation.MAX_RETRIES, record["max_retries"])
            expected_at = now + datetime.timedelta(minutes=delay)
            self.assertEqual(
                expected_at,
                datetime.datetime.fromisoformat(record["next_retry_at"]),
            )
            now = expected_at

        # 第 24 次重试也失败 → 达上限 blocked
        automation._mark_failure(record, "daily_summary", "final-err", now)
        self.assertEqual("blocked", record["status"])
        self.assertEqual(automation.MAX_RETRIES, record["retries"])
        self.assertEqual("", record["next_retry_at"])


class RunAutomationTests(AutomationBase):
    def test_run_due_returns_immediately_when_automation_disabled(self):
        settings.CONFIG["automation"] = {"enabled": False}
        automation.run_due_automatic_tasks()
        self.assertFalse((settings.ANALYSIS_DIR / ".automation-state.json").exists())

    def test_successful_generation_marks_task_ok(self):
        self._diary("2026-07-14")
        with patch.object(
            automation, "_run_generation", return_value=("总结", True)
        ) as generate:
            automation.run_due_automatic_tasks()
        generate.assert_called()
        state = automation._load_automation_state()
        self.assertEqual("ok", self._record(state, "daily_summary")["status"])

    def test_failed_generation_waits_for_backoff_before_retrying(self):
        self._diary("2026-07-14")
        with patch.object(
            automation, "_run_generation", return_value=("模型失败", False)
        ) as generate:
            automation.run_due_automatic_tasks()  # 首次失败 → 1 分钟后重试
        generate.assert_called_once()
        record = self._record(automation._load_automation_state(), "daily_summary")
        self.assertEqual("failed", record["status"])
        self.assertEqual(0, record["retries"])
        first_retry_at = datetime.datetime.fromisoformat(record["next_retry_at"])
        self.assertEqual(self._now() + datetime.timedelta(minutes=1), first_retry_at)

        # 30 秒后尚未到期：不重试
        self._set_now(self._now() + datetime.timedelta(seconds=30))
        with patch.object(
            automation, "_run_generation", side_effect=AssertionError("不应生成")
        ):
            automation.run_due_automatic_tasks()

        # 到 1 分钟：执行第 1 次重试，失败后切到 5 分钟间隔
        self._set_now(first_retry_at)
        with patch.object(
            automation, "_run_generation", return_value=("仍失败", False)
        ):
            automation.run_due_automatic_tasks()
        record = self._record(automation._load_automation_state(), "daily_summary")
        self.assertEqual(1, record["retries"])
        self.assertEqual(
            first_retry_at + datetime.timedelta(minutes=5),
            datetime.datetime.fromisoformat(record["next_retry_at"]),
        )

    def test_status_snapshot_includes_retries_and_countdown(self):
        self._diary("2026-07-14")
        with patch.object(
            automation, "_run_generation", return_value=("模型超时", False)
        ):
            automation.run_due_automatic_tasks()
        # 20 秒后查询状态：应剩 40 秒
        self._set_now(self._now() + datetime.timedelta(seconds=20))
        snapshot = automation.automation_status_snapshot()
        daily = snapshot["tasks"]["daily_summary"]
        self.assertEqual("failed", daily["status"])
        self.assertEqual(0, daily["retries"])
        self.assertEqual(24, daily["max_retries"])
        self.assertEqual(40, daily["next_retry_in_seconds"])
        self.assertIn("last_detection_at", snapshot)

    def test_period_rollover_drops_previous_failure(self):
        self._diary("2026-07-14")
        with patch.object(
            automation, "_run_generation", return_value=("失败", False)
        ):
            automation.run_due_automatic_tasks()
        record = self._record(automation._load_automation_state(), "daily_summary")
        self.assertEqual("failed", record["status"])

        self._set_now(datetime.datetime(2026, 7, 16, 10, 0))
        self._diary("2026-07-15")
        with patch.object(
            automation, "_run_generation", return_value=("成功", True)
        ):
            automation.run_due_automatic_tasks()
        rec = self._record(automation._load_automation_state(), "daily_summary")
        self.assertEqual("ok", rec["status"])
        self.assertEqual("2026-07-15|2026-07-15", rec["target_key"])
        self.assertEqual(0, rec["retries"])

    def test_unconfigured_when_model_not_ready(self):
        self._diary("2026-07-14")
        with patch.object(
            automation, "_model_ready", return_value=(False, "模型 api_key 为空")
        ):
            automation.run_due_automatic_tasks()
        record = self._record(automation._load_automation_state(), "daily_summary")
        self.assertEqual("unconfigured", record["status"])
        self.assertIn("api_key", record["error"])
        self.assertEqual("", record["next_retry_at"])

    def test_stale_running_recovers_and_regenerates(self):
        self._diary("2026-07-14")
        old_start = self._now() - datetime.timedelta(
            seconds=automation._RUNNING_STALE_SECONDS + 1
        )
        automation._save_automation_state(
            {
                "tasks": {
                    "daily_summary": {
                        "status": "running",
                        "started_at": automation._now_text(old_start),
                        "target_key": "2026-07-14|2026-07-14",
                    }
                }
            }
        )
        with patch.object(
            automation, "_run_generation", return_value=("总结", True)
        ) as generate:
            automation.run_due_automatic_tasks()
        generate.assert_called_once()
        rec = self._record(automation._load_automation_state(), "daily_summary")
        self.assertEqual("ok", rec["status"])


if __name__ == "__main__":
    unittest.main()

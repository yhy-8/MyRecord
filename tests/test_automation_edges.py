"""自动任务调度的补充边界测试（不触发真实 AI/网络）。"""

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.ai import settings
from server.ai.analysis import automation


class AutomationEdgeBase(unittest.TestCase):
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
                "api_key": "secret",
            },
        }
        AutomationEdgeBase._Fixed._now = datetime.datetime(2026, 7, 15, 10, 0)
        automation.datetime.datetime = AutomationEdgeBase._Fixed

    def tearDown(self):
        automation.datetime.datetime = self.original_dt_class
        settings.DIARY_DIR = self.original_diary
        settings.ANALYSIS_DIR = self.original_analysis
        settings.CONFIG = self.original_config
        automation._run_generation = self.original_run_generation
        self.tmp.cleanup()

    class _Fixed(datetime.datetime):
        _now = datetime.datetime(2026, 7, 15, 10, 0)

        @classmethod
        def now(cls, tz=None):
            return cls._now

    @staticmethod
    def _now():
        return AutomationEdgeBase._Fixed._now

    def _diary(self, date: str, summary: str = "暂无今日总结。"):
        path = settings.DIARY_DIR / f"{date}.md"
        path.write_text(
            f"# {date}\n\n<summary>\n{summary}\n</summary>\n\n---\n\n**09:00:** 内容",
            encoding="utf-8",
        )
        return path

    def _record(self, state: dict, task: str) -> dict:
        return state.setdefault("tasks", {}).setdefault(task, {})


class ModelReadyTests(AutomationEdgeBase):
    def test_model_ready_when_get_model_raises(self):
        with patch.object(
            automation.settings.ModelConfig,
            "get_model",
            side_effect=RuntimeError("no model"),
        ):
            ready, reason = automation._model_ready()
        self.assertFalse(ready)
        self.assertIn("模型配置无效", reason)

    def test_model_ready_api_url_empty(self):
        with patch.object(
            automation.settings.ModelConfig,
            "get_model",
            return_value={"name": "m", "api_url": "", "api_key": "x"},
        ):
            ready, reason = automation._model_ready()
        self.assertFalse(ready)
        self.assertIn("api_url 为空", reason)

    def test_model_ready_api_key_empty(self):
        with patch.object(
            automation.settings.ModelConfig,
            "get_model",
            return_value={"name": "m", "api_url": "https://x", "api_key": ""},
        ):
            ready, reason = automation._model_ready()
        self.assertFalse(ready)
        self.assertIn("api_key 为空", reason)

    def test_model_ready_ok(self):
        with patch.object(
            automation.settings.ModelConfig,
            "get_model",
            return_value={"name": "m", "api_url": "https://x", "api_key": "sk"},
        ):
            ready, reason = automation._model_ready()
        self.assertTrue(ready)
        self.assertEqual("", reason)


class RunGenerationDispatchTests(AutomationEdgeBase):
    def test_run_generation_dispatches_daily_weekly_monthly(self):
        with patch.object(
            automation, "summarize_diary", return_value=("日总结", True)
        ) as sd, patch.object(
            automation,
            "generate_analysis_report",
            return_value=("周报", True, Path("/tmp/w.md")),
        ) as gap, patch.object(
            automation.settings.ModelConfig,
            "get_model",
            return_value={"name": "mock"},
        ):
            _, ok = automation._run_generation(
                "daily_summary", {"start": "2026-07-14", "end": "2026-07-14"}
            )
            self.assertTrue(ok)
            sd.assert_called_once_with("2026-07-14", {"name": "mock"})

            gap.reset_mock()
            _, ok2 = automation._run_generation(
                "weekly_report", {"start": "2026-07-06", "end": "2026-07-12"}
            )
            self.assertTrue(ok2)
            gap.assert_called_once_with(
                "weekly", datetime.date(2026, 7, 6), {"name": "mock"}
            )

            gap.reset_mock()
            _, ok3 = automation._run_generation(
                "monthly_report", {"start": "2026-06-01", "end": "2026-06-30"}
            )
            self.assertTrue(ok3)
            gap.assert_called_once_with(
                "monthly", datetime.date(2026, 6, 1), {"name": "mock"}
            )


class RetryAndDetectionDueTests(AutomationEdgeBase):
    def test_retry_due_invalid_next_retry_at_is_not_due(self):
        record = {"status": "failed", "next_retry_at": "not-a-date"}
        self.assertFalse(automation._retry_due(record, self._now()))

    def test_retry_due_pending_is_immediately_due(self):
        record = {"status": "pending", "next_retry_at": ""}
        self.assertTrue(automation._retry_due(record, self._now()))

    def test_detection_due_invalid_last_detection_returns_true(self):
        state = {"last_detection_at": "garbage"}
        self.assertTrue(automation._detection_due(state, self._now()))


class BusyDeferralTests(AutomationEdgeBase):
    def test_report_lock_busy_keeps_pending_without_attempts(self):
        self._diary("2026-07-14")
        self._diary("2026-07-08")
        from server.ai.analysis.orchestrator import REPORT_BUSY_MESSAGE

        with patch.object(
            automation, "_run_generation", return_value=(REPORT_BUSY_MESSAGE, False)
        ):
            automation.run_due_automatic_tasks()
        record = self._record(automation._load_automation_state(), "daily_summary")
        self.assertEqual("pending", record["status"])
        self.assertEqual(0, record["attempts"])
        self.assertEqual(0, record["retries"])
        self.assertEqual(REPORT_BUSY_MESSAGE, record["error"])


class ProcessDueSkipTests(AutomationEdgeBase):
    def test_blocked_task_does_not_regenerate(self):
        state = {
            "tasks": {
                "weekly_report": {
                    "status": "blocked",
                    "attempts": 25,
                    "retries": 24,
                    "target_key": "2026-07-06|2026-07-12",
                }
            }
        }
        automation._save_automation_state(state)
        self._diary("2026-07-08")
        with patch.object(automation, "_model_ready", return_value=(True, "")), patch.object(
            automation,
            "_run_generation",
            side_effect=AssertionError("blocked 不应再生成"),
        ):
            automation._process_due(
                automation._load_automation_state(),
                self._now(),
                settings.CONFIG["automation"],
            )
        rec = self._record(automation._load_automation_state(), "weekly_report")
        self.assertEqual("blocked", rec["status"])

    def test_fresh_running_task_is_not_restarted(self):
        state = {
            "tasks": {
                "daily_summary": {
                    "status": "running",
                    "started_at": automation._now_text(self._now()),
                    "target_key": "2026-07-14|2026-07-14",
                }
            }
        }
        automation._save_automation_state(state)
        self._diary("2026-07-14")
        with patch.object(
            automation,
            "_run_generation",
            side_effect=AssertionError("非陈旧 running 不应重新生成"),
        ):
            automation._process_due(
                automation._load_automation_state(),
                self._now(),
                settings.CONFIG["automation"],
            )


class AutomationConfigGuardTests(AutomationEdgeBase):
    def test_run_due_returns_when_automation_not_a_dict(self):
        settings.CONFIG["automation"] = "not-a-dict"
        with patch("server.ai.analysis.automation.logger.error") as le:
            automation.run_due_automatic_tasks()
        le.assert_called()
        self.assertFalse((settings.ANALYSIS_DIR / ".automation-state.json").exists())

    def test_scan_pops_disabled_task_state(self):
        automation._save_automation_state(
            {"tasks": {"weekly_report": {"status": "failed"}}}
        )
        automation_configured = {
            "enabled": True,
            "daily_summary": True,
            "weekly_report": False,
            "monthly_report": True,
        }
        state = automation._load_automation_state()
        automation._scan_missing(state, self._now(), automation_configured)
        self.assertNotIn("weekly_report", state.get("tasks", {}))


class StatusSnapshotRetryDueTests(AutomationEdgeBase):
    def test_failed_snapshot_marks_retry_due_when_past_next(self):
        state = {
            "tasks": {
                "daily_summary": {
                    "status": "failed",
                    "attempts": 2,
                    "next_retry_at": automation._now_text(
                        self._now() - datetime.timedelta(minutes=1)
                    ),
                    "target_key": "2026-07-14|2026-07-14",
                }
            }
        }
        automation._save_automation_state(state)
        snapshot = automation.automation_status_snapshot()
        daily = snapshot["tasks"]["daily_summary"]
        self.assertTrue(daily.get("retry_due"))
        self.assertEqual(0, daily["next_retry_in_seconds"])
        self.assertEqual(1, daily["retries"])
        self.assertEqual(24, daily["max_retries"])

    def test_no_manual_retry_function_exported(self):
        self.assertFalse(hasattr(automation, "retry_failed_automatic_tasks"))

    def test_unexpected_exception_in_generation_marks_failed_and_continues(self):
        """单任务抛未捕获异常时记录失败、不卡在 running，且不阻断同轮后续任务。"""
        self._diary("2026-07-14")
        self._diary("2026-07-08")

        def flaky(task, target):
            if task == "daily_summary":
                raise RuntimeError("disk io boom")
            return ("周报成功", True)

        with patch.object(automation, "_run_generation", side_effect=flaky):
            automation.run_due_automatic_tasks()
        state = automation._load_automation_state()
        self.assertEqual("failed", self._record(state, "daily_summary")["status"])
        self.assertIn("disk io boom", self._record(state, "daily_summary")["error"])
        self.assertEqual("ok", self._record(state, "weekly_report")["status"])


if __name__ == "__main__":
    unittest.main()

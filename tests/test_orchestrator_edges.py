"""reports 的异常/边界路径测试（总结校验、引用解析、报告锁与错误处理）。"""

import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.ai import reports
from server.ai.ai_client import AIResponse


class ReportsEdgeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.diary = root / "Records"
        self.analysis = root / "AnalysisReports"
        self.diary.mkdir(parents=True, exist_ok=True)
        self.analysis.mkdir(parents=True, exist_ok=True)
        self.model = {
            "name": "mock",
            "model_id": "mock-id",
            "api_url": "https://example.test/v1",
            "api_key": "sk",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _diary(self, date, lines):
        body = "\n".join(lines)
        (self.diary / f"{date}.md").write_text(
            f"# {date}\n\n<summary>\n暂无今日总结。\n</summary>\n\n---\n"
            f"## 原始记录流\n\n{body}\n",
            encoding="utf-8",
        )


class SummaryValidationTests(ReportsEdgeBase):
    def test_validation_rejects_invalid_shapes(self):
        self.assertIn("总结不是文本", reports._normalize_daily_summary(123)[1])
        self.assertIn("总结为空", reports._normalize_daily_summary("   ")[1])
        self.assertIn("总结输出了 JSON", reports._normalize_daily_summary('{"summary": "x"}')[1])
        self.assertIn("总结包含代码围栏", reports._normalize_daily_summary("正文\n```\n内\n```")[1])
        self.assertIn(
            "总结包含非外层 summary 标签",
            reports._normalize_daily_summary("文本 <summary>嵌</summary> 内容")[1],
        )
        self.assertIn(
            "总结包含正文内标题",
            reports._normalize_daily_summary("正文\n## 小标题\n内容")[1],
        )

    def test_outer_wrappers_are_stripped(self):
        summary, errors = reports._normalize_daily_summary("```markdown\n# 标题\n有效正文\n```")
        self.assertEqual("有效正文", summary)
        self.assertEqual([], errors)

    def test_summarize_missing_diary_and_lock_error(self):
        msg, ok = reports.summarize_diary("2099-01-01", self.model, records_dir=self.diary)
        self.assertFalse(ok)
        self.assertIn("找不到", msg)

        self._diary("2026-07-14", ["**09:00:** 内容"])
        with patch.object(reports, "call_ai", return_value=AIResponse("- 要点", True)), patch.object(
            reports.Store, "update_summary", side_effect=RuntimeError("日记文件锁获取失败")
        ):
            msg, ok = reports.summarize_diary("2026-07-14", self.model, records_dir=self.diary)
        self.assertFalse(ok)
        self.assertIn("日记文件锁获取失败", msg)


class ReportParseEdgeTests(ReportsEdgeBase):
    def test_invalid_json_shapes_raise(self):
        for bad in ("[1,2,3]", '{"references": []}', '{"summary": 5}'):
            with self.assertRaises(reports.ReportError):
                reports._parse_report_response(bad, [])

    def test_references_not_list_becomes_empty(self):
        _, refs = reports._parse_report_response(
            '{"summary": "正文。[1]", "references": "oops"}', []
        )
        self.assertEqual([], refs)

    def test_reference_id_validation_and_normalization(self):
        records = [{"date": "2026-07-14", "line": 10, "text": "A"}]
        raw = json.dumps(
            {
                "summary": "正文",
                "references": [
                    {"id": "2", "source": "R-20260714-10"},
                    {"id": 1, "source": "R-20260714-5"},
                    {"id": None, "source": "R-20260714-5"},
                    {"id": True, "source": "R-20260714-5"},
                    {"id": 0, "source": "R-20260714-5"},
                    {"id": "bad", "source": "R-20260714-5"},
                    {"source": "R-20260714-1"},
                    {"id": 3, "source": "R-NOPE-1"},
                    {"id": 4, "source": "R-20260714-99"},
                ],
            },
            ensure_ascii=False,
        )
        summary, refs = reports._parse_report_response(raw, records)
        self.assertEqual("正文", summary)
        self.assertEqual(
            [
                {"id": 1, "source": "R-20260714-5"},
                {"id": 2, "source": "R-20260714-10"},
            ],
            refs,
        )

    def test_source_table_and_duration_labels(self):
        self.assertEqual("", reports._source_table([]))
        self.assertEqual(
            "## 来源\n[1] R-20260714-1  \n[2] R-20260714-2-3  ",
            reports._source_table(
                [{"id": 1, "source": "R-20260714-1"}, {"id": 2, "source": "R-20260714-2-3"}]
            ),
        )
        self.assertEqual("2 小时 3 分 4 秒", reports._duration_label(2 * 3600 + 3 * 60 + 4))


class GenerateReportGuardTests(ReportsEdgeBase):
    def test_invalid_kind_and_busy_lock_and_no_standard_records(self):
        msg, ok, path = reports.generate_analysis_report(
            "yearly", datetime.date(2026, 7, 14), self.model,
            records_dir=self.diary, analysis_dir=self.analysis,
        )
        self.assertFalse(ok)
        self.assertIsNone(path)
        self.assertIn("weekly", msg)

        with patch.object(reports.FileLock, "acquire", return_value=None):
            msg, ok, path = reports.generate_analysis_report(
                "weekly", datetime.date(2026, 7, 14), self.model,
                records_dir=self.diary, analysis_dir=self.analysis,
            )
        self.assertFalse(ok)
        self.assertEqual(reports.REPORT_BUSY_MESSAGE, msg)

        self._diary("2026-07-14", ["普通文本，不含标准记录头"])
        msg, ok, _ = reports.generate_analysis_report(
            "weekly", datetime.date(2026, 7, 14), self.model,
            records_dir=self.diary, analysis_dir=self.analysis,
        )
        self.assertFalse(ok)
        self.assertIn("没有可识别的标准记录", msg)

    def test_input_limit_and_empty_or_failed_model_response(self):
        self._diary("2026-07-14", ["**09:00:** 一条标准记录"])
        with patch.object(reports, "_MAX_REPORT_INPUT_CHARS", 1):
            msg, ok, _ = reports.generate_analysis_report(
                "weekly", datetime.date(2026, 7, 14), self.model,
                records_dir=self.diary, analysis_dir=self.analysis,
            )
        self.assertFalse(ok)
        self.assertIn("安全上限", msg)

        with patch.object(reports, "call_ai", return_value=AIResponse("   ", True)):
            msg, ok, _ = reports.generate_analysis_report(
                "weekly", datetime.date(2026, 7, 14), self.model,
                records_dir=self.diary, analysis_dir=self.analysis,
            )
        self.assertFalse(ok)
        self.assertIn("报告正文为空", msg)

        with patch.object(
            reports, "call_ai", return_value=AIResponse("输出截断: 达到长度上限", False)
        ):
            msg, ok, _ = reports.generate_analysis_report(
                "weekly", datetime.date(2026, 7, 14), self.model,
                records_dir=self.diary, analysis_dir=self.analysis,
            )
        self.assertFalse(ok)
        self.assertIn("输出未完整交付", msg)

        with patch.object(reports, "call_ai", side_effect=RuntimeError("boom")):
            msg, ok, _ = reports.generate_analysis_report(
                "weekly", datetime.date(2026, 7, 14), self.model,
                records_dir=self.diary, analysis_dir=self.analysis,
            )
        self.assertFalse(ok)
        self.assertIn("boom", msg)


if __name__ == "__main__":
    unittest.main()

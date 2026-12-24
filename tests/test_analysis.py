import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.ai import reports
from server.ai.ai_client import AIResponse


class RecordReadAndPromptTests(unittest.TestCase):
    """AI 读取日记正文时剥离 myrecord-* 隐藏标记；报告提示词自洽。"""

    def test_period_records_ignore_markers(self):
        sample = (
            "# 2026-07-14\n\n<summary>\n暂无今日总结。\n</summary>\n\n---\n"
            "## 原始记录流\n\n"
            "<!-- myrecord-time:1783987200000 -->\n"
            "<!-- myrecord-device:MK8 -->\n"
            "**08:00 [MK8]:** 今天去爬山\n\n"
            "<!-- myrecord-tombstone-time:1783989000000 -->\n\n"
            "<!-- myrecord-time:1783990800000 -->\n"
            "**09:00:** 记录了一段想法\n"
        )
        records = reports.period_records([("2026-07-14", sample)])
        self.assertEqual(len(records), 2)
        self.assertEqual("今天去爬山", records[0]["text"])
        self.assertEqual("记录了一段想法", records[1]["text"])
        for record in records:
            self.assertNotIn("<!--", record["text"])
            self.assertNotIn("tag", record)

    def test_report_prompt_mentions_citation_and_json_references(self):
        prompt = reports._build_report_prompt("weekly", "[20260714]\n1: 内容")
        self.assertIn("引用规则", prompt)
        self.assertIn("references", prompt)
        self.assertIn("只引用输入中实际出现的行号", prompt)
        self.assertIn("纯 JSON", prompt)
        self.assertIn("[20260714]", prompt)

    def test_is_json_container(self):
        self.assertTrue(reports.is_json_container('{"a": 1}'))
        self.assertFalse(reports.is_json_container("正文"))


class AnalysisWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.records_dir = root / "Records"
        self.analysis_dir = root / "AnalysisReports"
        self.records_dir.mkdir()
        self.ai_calls: list[str] = []
        self._call_patch = patch.object(reports, "call_ai", side_effect=self.fake_call_ai)
        self._call_patch.start()

    def tearDown(self):
        self._call_patch.stop()
        self.temp_dir.cleanup()

    def fake_call_ai(self, prompt, model_cfg, **kwargs):
        self.ai_calls.append(prompt)
        if "[程序周期报告任务]" not in prompt:
            return AIResponse("测试总结", True)
        return AIResponse(
            json.dumps(
                {
                    "summary": (
                        "## 本周回顾\n- 完成记录模块开发。[1]\n\n"
                        "## 遇到的问题\n- 修复同步丢帧。[2]"
                    ),
                    "references": [
                        {"id": 1, "source": "R-20260714-10"},
                        {"id": 2, "source": "R-20260714-10-10"},
                    ],
                },
                ensure_ascii=False,
            ),
            True,
            {
                "usage": {
                    "prompt_tokens": 7,
                    "completion_tokens": 3,
                    "total_tokens": 10,
                    "cached_tokens": 2,
                    "cache_miss_tokens": 5,
                }
            },
        )

    def write_diary(self, date: str) -> Path:
        path = self.records_dir / f"{date}.md"
        raw = "**09:00:** 我开始重视记录是否可以验证。\n\n"
        path.write_text(
            f"# {date}\n\n<summary>\n旧总结\n</summary>\n\n---\n## 原始记录流\n\n{raw}",
            encoding="utf-8",
        )
        return path

    # ---- 每日总结 ----

    def test_summary_only_replaces_summary_region(self):
        diary = self.write_diary("2026-07-14")
        seen_kwargs = []

        def spy_call(prompt, model_cfg, **kwargs):
            seen_kwargs.append(kwargs)
            return AIResponse("测试总结", True)

        with patch.object(reports, "call_ai", side_effect=spy_call):
            _, success = reports.summarize_diary(
                "2026-07-14",
                {"name": "mock", "reasoning_effort": "high"},
                records_dir=self.records_dir,
            )
        self.assertTrue(success)
        self.assertNotIn("thinking", seen_kwargs[0])
        self.assertGreaterEqual(seen_kwargs[0]["max_tokens"], 16384)
        content = diary.read_text(encoding="utf-8")
        self.assertIn("<summary>\n测试总结\n</summary>", content)
        self.assertIn("我开始重视记录是否可以验证", content)

    def test_summary_removes_one_outer_wrapper_and_leading_heading(self):
        diary = self.write_diary("2026-07-14")
        wrapped = "```markdown\n<summary>\n# 日记总结\n有效正文\n</summary>\n```"
        with patch.object(reports, "call_ai", return_value=AIResponse(wrapped, True)) as call_model:
            summary, success = reports.summarize_diary(
                "2026-07-14", {"name": "mock"}, records_dir=self.records_dir
            )

        self.assertTrue(success)
        self.assertEqual("有效正文", summary)
        self.assertIn("<summary>\n有效正文\n</summary>", diary.read_text(encoding="utf-8"))
        self.assertEqual(1, call_model.call_count)

    def test_summary_format_error_gets_configured_bounded_revision(self):
        self.write_diary("2026-07-14")
        responses = iter(
            [
                AIResponse("正文\n## 不应保留的小节\n内容", True),
                AIResponse("修订后的连续正文", True),
            ]
        )
        prompts = []

        def reply(prompt, *_args, **_kwargs):
            prompts.append(prompt)
            return next(responses)

        with patch.object(reports, "_DAILY_SUMMARY_FORMAT_RETRIES", 1), patch.object(
            reports, "call_ai", side_effect=reply
        ):
            summary, success = reports.summarize_diary(
                "2026-07-14", {"name": "mock"}, records_dir=self.records_dir
            )

        self.assertTrue(success)
        self.assertEqual("修订后的连续正文", summary)
        self.assertIn("中控格式修正", prompts[1])
        self.assertIn("正文内标题", prompts[1])

    def test_summary_rejects_json_after_retry_limit(self):
        diary = self.write_diary("2026-07-14")
        original = diary.read_text(encoding="utf-8")
        with patch.object(reports, "_DAILY_SUMMARY_FORMAT_RETRIES", 0), patch.object(
            reports, "call_ai", return_value=AIResponse('{"summary":"正文"}', True)
        ):
            _, success = reports.summarize_diary(
                "2026-07-14", {"name": "mock"}, records_dir=self.records_dir
            )

        self.assertFalse(success)
        self.assertEqual(original, diary.read_text(encoding="utf-8"))

    def test_summary_does_not_write_when_diary_changes_during_model_call(self):
        diary = self.write_diary("2026-07-14")

        def mutate_then_reply(*args, **kwargs):
            diary.write_text(
                diary.read_text(encoding="utf-8") + "**10:00:** 模型调用期间新增\n",
                encoding="utf-8",
            )
            return AIResponse("过时总结", True)

        with patch.object(reports, "call_ai", side_effect=mutate_then_reply):
            _, success = reports.summarize_diary(
                "2026-07-14", {"name": "mock"}, records_dir=self.records_dir
            )

        self.assertFalse(success)
        self.assertNotIn("过时总结", diary.read_text(encoding="utf-8"))

    # ---- 周报 / 月报（单次调用，无多 Agent/审核循环） ----

    def test_weekly_report_is_single_pass_with_citation(self):
        day = datetime.date(2026, 7, 14)
        diary = self.write_diary(day.isoformat())
        original = diary.read_bytes()
        _, success, path = reports.generate_analysis_report(
            "weekly", day, {"name": "mock"}, records_dir=self.records_dir, analysis_dir=self.analysis_dir
        )
        self.assertTrue(success)
        self.assertEqual(1, len(self.ai_calls))
        content = path.read_text(encoding="utf-8")
        self.assertIn("分析周报", content)
        self.assertIn("使用模型：mock", content)
        self.assertIn("Token 用量", content)
        self.assertIn("本周回顾", content)
        self.assertIn("[1]", content)
        self.assertIn("## 来源", content)
        self.assertIn("R-20260714-10", content)
        self.assertEqual(original, diary.read_bytes())

    def test_report_header_metadata_and_source_rows_end_with_two_spaces(self):
        day = datetime.date(2026, 7, 14)
        self.write_diary(day.isoformat())
        _, success, path = reports.generate_analysis_report(
            "weekly", day, {"name": "mock"}, records_dir=self.records_dir, analysis_dir=self.analysis_dir
        )
        self.assertTrue(success)
        lines = path.read_text(encoding="utf-8").splitlines()
        header_lines = [line for line in lines if line.startswith("> ")]
        self.assertTrue(header_lines)
        for line in header_lines:
            self.assertTrue(line.endswith("  "), f"块引用行应以两个空格结尾: {line!r}")

        idx = lines.index("## 来源")
        source_lines = [line for line in lines[idx + 1 :] if line.strip()]
        self.assertTrue(source_lines)
        for line in source_lines:
            self.assertTrue(line.endswith("  "), f"来源行应以两个空格结尾: {line!r}")

    def test_weekly_report_input_labels_records_with_date_and_line(self):
        day = datetime.date(2026, 7, 14)
        self.write_diary(day.isoformat())
        _, success, path = reports.generate_analysis_report(
            "weekly", day, {"name": "mock"}, records_dir=self.records_dir, analysis_dir=self.analysis_dir
        )
        self.assertTrue(success)
        report_prompt = self.ai_calls[0]
        self.assertIn("[20260714]", report_prompt)
        self.assertIn("10:", report_prompt)
        self.assertIn("R-20260714", path.read_text(encoding="utf-8"))

    def test_weekly_report_without_records_fails_cleanly(self):
        day = datetime.date(2026, 7, 14)
        message, success, path = reports.generate_analysis_report(
            "weekly", day, {"name": "mock"}, records_dir=self.records_dir, analysis_dir=self.analysis_dir
        )
        self.assertFalse(success)
        self.assertIsNone(path)
        self.assertIn("没有日记记录", message)

    def test_monthly_report_does_not_reuse_weekly_report(self):
        week_anchor = datetime.date(2026, 7, 14)
        self.write_diary(week_anchor.isoformat())
        _, weekly_ok, _ = reports.generate_analysis_report(
            "weekly", week_anchor, {"name": "mock"}, records_dir=self.records_dir, analysis_dir=self.analysis_dir
        )
        self.assertTrue(weekly_ok)
        self.ai_calls.clear()

        month_anchor = datetime.date(2026, 7, 20)
        self.write_diary(month_anchor.isoformat())
        _, monthly_ok, path = reports.generate_analysis_report(
            "monthly", month_anchor, {"name": "mock"}, records_dir=self.records_dir, analysis_dir=self.analysis_dir
        )
        self.assertTrue(monthly_ok)
        self.assertNotIn("周报", self.ai_calls[0])
        self.assertIn("分析月报", path.read_text(encoding="utf-8"))

    def test_report_parse_strips_fence_and_validates_references(self):
        records = [
            {"date": "2026-07-14", "line": 10, "text": "A"},
            {"date": "2026-07-15", "line": 3, "text": "B"},
        ]
        raw = "```json\n" + json.dumps(
            {
                "summary": "正文。[1]",
                "references": [
                    {"id": 1, "source": "R-20260714-10"},
                    {"id": 2, "source": "R-20260714-10-11"},
                    {"id": 3, "source": "R-99999999-1"},
                ],
            },
            ensure_ascii=False,
        ) + "```"
        summary, refs = reports._parse_report_response(raw, records)
        self.assertEqual("正文。[1]", summary)
        self.assertEqual([{"id": 1, "source": "R-20260714-10"}], refs)

    def test_report_parse_rejects_start_line_below_one_and_non_json(self):
        records = [{"date": "2026-07-14", "line": 10, "text": "A"}]
        raw = json.dumps(
            {
                "summary": "正文。[1]",
                "references": [
                    {"id": 1, "source": "R-20260714-0"},
                    {"id": 2, "source": "R-20260714-2-1"},
                ],
            },
            ensure_ascii=False,
        )
        summary, refs = reports._parse_report_response(raw, records)
        self.assertEqual([], refs)
        with self.assertRaises(reports.ReportError):
            reports._parse_report_response("## 本周回顾\n- 纯 Markdown。", [])


if __name__ == "__main__":
    unittest.main()

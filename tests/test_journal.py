import tempfile
import unittest
from pathlib import Path

from server.ai.reports import period_records
from server.hub.store import Store


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.records_dir = Path(self.temp_dir.name) / "Records"
        self.records_dir.mkdir()
        self.store = Store(self.records_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_record_source_id_is_date_line_based(self):
        first = period_records([("2026-07-15", "**09:00:** 原内容")])[0]
        changed = period_records([("2026-07-15", "**09:00:** 新内容")])[0]
        second_line = period_records(
            [("2026-07-15", "**09:00:** A\n\n**10:00:** B")]
        )[1]

        self.assertEqual("R-20260715-1", first["source_id"])
        self.assertEqual(1, first["line"])
        self.assertEqual(first["source_id"], changed["source_id"])
        self.assertEqual("R-20260715-3", second_line["source_id"])
        self.assertEqual(3, second_line["line"])

    def test_period_records_skips_summary_region_and_keeps_line_numbers(self):
        content = (
            "# 2026-07-15\n\n"
            "<summary>\n**09:00 会议:** 总结里的一条假记录\n</summary>\n"
            "\n---\n## 原始记录流\n\n"
            "**09:00:** 真实记录\n"
        )
        records = period_records([("2026-07-15", content)])

        self.assertEqual(1, len(records))
        self.assertEqual("真实记录", records[0]["text"])
        self.assertEqual("R-20260715-10", records[0]["source_id"])
        self.assertEqual(10, records[0]["line"])

    def test_summary_replacement_preserves_backslashes_literally(self):
        path = self.records_dir / "2026-07-15.md"
        path.write_text(
            "# 2026-07-15\n\n<summary>\n旧总结\n</summary>\n\n**09:00:** 内容\n",
            encoding="utf-8",
        )
        summary = r"路径 C:\Users\name；引用 \1；正则 \d+"

        message = self.store.update_summary("2026-07-15", summary)

        self.assertIn("已写入", message)
        self.assertIn(summary, path.read_text(encoding="utf-8"))

    def test_summary_rejects_stale_source_hash(self):
        path = self.records_dir / "2026-07-15.md"
        path.write_text(
            "# 2026-07-15\n\n<summary>\n旧总结\n</summary>\n",
            encoding="utf-8",
        )

        message = self.store.update_summary(
            "2026-07-15", "新总结", expected_content_hash="stale"
        )

        self.assertIn("发生变化", message)
        self.assertNotIn("新总结", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

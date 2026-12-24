"""hub/stdio.py 的 ping / reports_list / report_file 测试。"""

import tempfile
import unittest
from pathlib import Path

from server.hub.stdio import StdioSession
from server.hub.store import Store


class StdioReportsAndPingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._dir = Path(self._tmp.name)
        self.store = Store(self._dir / "Records")

        base = self._dir / "AnalysisReports"
        weekly = base / "Weekly"
        monthly = base / "Monthly"
        weekly.mkdir(parents=True, exist_ok=True)
        monthly.mkdir(parents=True, exist_ok=True)
        (weekly / "2026-07-06_to_2026-07-12.md").write_text("# 周报内容\n正文", encoding="utf-8")
        (monthly / "2026-07.md").write_text("# 月报内容\n正文", encoding="utf-8")

        def list_reports(kind):
            prefix = (base / (kind or "")).resolve()
            if not prefix.is_relative_to(base.resolve()) or not prefix.is_dir():
                return []
            return sorted(
                p.relative_to(base.resolve()).as_posix() for p in prefix.rglob("*.md")
            )

        def read_report(rel):
            target = (base / rel).resolve()
            if not target.is_relative_to(base.resolve()) or not target.is_file():
                return None
            return target.read_text(encoding="utf-8")

        self.session = StdioSession(
            self.store,
            list_reports=list_reports,
            read_report=read_report,
            watch_interval=0,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_ping(self):
        r = self.session.handle_request({"id": 1, "op": "ping"})
        self.assertTrue(r["ok"])
        self.assertTrue(r["data"]["ok"])

    def test_reports_list_has_sha256_and_rel(self):
        r = self.session.handle_request({"id": 1, "op": "reports_list"})
        self.assertTrue(r["ok"])
        files = r["data"]["files"]
        rels = {f["rel"] for f in files}
        self.assertEqual({"Weekly/2026-07-06_to_2026-07-12.md", "Monthly/2026-07.md"}, rels)
        for f in files:
            self.assertEqual(64, len(f["sha256"]))

    def test_reports_list_kind_filter(self):
        r = self.session.handle_request({"id": 1, "op": "reports_list", "kind": "Weekly"})
        self.assertEqual(["Weekly/2026-07-06_to_2026-07-12.md"], [f["rel"] for f in r["data"]["files"]])
        r2 = self.session.handle_request({"id": 2, "op": "reports_list", "kind": "nope"})
        self.assertEqual([], r2["data"]["files"])

    def test_report_file_returns_markdown(self):
        r = self.session.handle_request(
            {"id": 1, "op": "report_file", "rel": "Weekly/2026-07-06_to_2026-07-12.md"}
        )
        self.assertTrue(r["ok"])
        self.assertIn("# 周报内容", r["data"]["content"])

    def test_report_file_path_traversal_rejected(self):
        for bad in ("../outside.md", "Weekly/../../x.md", "../../../etc/passwd"):
            r = self.session.handle_request({"id": 1, "op": "report_file", "rel": bad})
            self.assertFalse(r["ok"])
            self.assertEqual(404, r["code"])

    def test_report_file_missing_returns_404(self):
        r = self.session.handle_request({"id": 1, "op": "report_file", "rel": "Monthly/2099-01.md"})
        self.assertFalse(r["ok"])
        self.assertEqual(404, r["code"])


if __name__ == "__main__":
    unittest.main()

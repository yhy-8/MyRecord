"""server/main.py 的 `run`（后台 AI + 备份）与 `stdio`（SSH 同步回调）路径测试。"""

import argparse
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import main as server_main
from server.ai import settings as ai_settings
from server.hub.store import Store, today_utc8


def _data_dir_config(data_dir: Path) -> dict:
    return {"server": {"data_dir": data_dir}, "raw": {}}


class RunAndStdioCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "data"
        self._orig_load = server_main.config.load
        server_main.config.load = lambda: _data_dir_config(self.data_dir)
        self.addCleanup(self._restore_config_load)

    def _restore_config_load(self):
        server_main.config.load = self._orig_load

    def test_run_executes_ai_and_backup_loop_without_network_ports(self):
        import server.ai.analysis as analysis
        import server.hub.backup as backup

        with patch.object(analysis, "_purge_empty_placeholder_days") as purge, patch.object(
            analysis, "run_due_automatic_tasks"
        ) as run_due, patch.object(backup, "run_backup_if_due") as run_bak, patch(
            "server.ai.logging_config.configure_logging"
        ), patch("server.main.print"), patch(
            "server.main.time.sleep", side_effect=KeyboardInterrupt
        ):
            rc = server_main._command_run(argparse.Namespace())

        self.assertEqual(0, rc)
        purge.assert_called_once()
        run_due.assert_called_once()
        run_bak.assert_called_once_with(self.data_dir)

    def test_stdio_wires_callbacks_correctly(self):
        store = Store(self.data_dir / "Records")
        today = today_utc8()
        store.append_entries(
            "cb", [{"entry_id": "a-1", "date": today, "ts": 1788652800000, "tag": "", "text": "hello"}]
        )
        reports = self.data_dir / "AnalysisReports" / "Weekly"
        reports.mkdir(parents=True, exist_ok=True)
        (reports / "2026-07-06_to_2026-07-12.md").write_text("# 周报内容", encoding="utf-8")
        (self.data_dir / "AnalysisReports" / ".automation-state.json").write_text(
            '{"tasks": {"weekly_report": {"status": "ok"}}}', encoding="utf-8"
        )

        captured = {}

        def fake_serve_stdio(st, **kwargs):
            captured["store"] = st
            captured.update(kwargs)
            return 0

        fake_config = {
            "model": {
                "name": "deepseek-chat",
                "model_id": "deepseek-chat",
                "api_url": "https://x",
                "api_key": "k",
            }
        }
        with patch("server.main.hub_stdio.serve_stdio", side_effect=fake_serve_stdio), patch(
            "server.ai.logging_config.configure_logging"
        ), patch.object(ai_settings, "CONFIG", fake_config):
            rc = server_main._command_stdio(argparse.Namespace())

            self.assertEqual(0, rc)
            lr = captured["list_reports"]
            self.assertEqual(["Weekly/2026-07-06_to_2026-07-12.md"], lr(""))
            self.assertEqual(["Weekly/2026-07-06_to_2026-07-12.md"], lr("Weekly"))
            self.assertEqual([], lr("../../../../etc"))

            rr = captured["read_report"]
            self.assertEqual("# 周报内容", rr("Weekly/2026-07-06_to_2026-07-12.md"))
            self.assertIsNone(rr("../outside.md"))
            self.assertIsNone(rr("NoSuch.md"))

            st = captured["automation_status"]()
            self.assertEqual("ok", st["tasks"]["weekly_report"]["status"])

            ai = captured["status_ai"]()
            self.assertEqual({"model": "deepseek-chat"}, ai)


class MainDispatchTest(unittest.TestCase):
    def test_main_no_command_defaults_to_run(self):
        with patch("server.main._command_run", return_value=7) as run:
            rc = server_main.main([])
        self.assertEqual(7, rc)
        run.assert_called_once()

    def test_main_dispatches_stdio(self):
        with patch("server.main._command_stdio", return_value=0) as stdio:
            rc = server_main.main(["stdio"])
        self.assertEqual(0, rc)
        stdio.assert_called_once()


if __name__ == "__main__":
    unittest.main()

"""server/main.py 的 `run`（后台 AI + 备份）与 `stdio`（SSH 同步回调）路径测试。"""

import argparse
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import main as server_main
from server.hub.store import Store, today_utc8


def _loaded_config(data_dir: Path, raw: dict | None = None) -> dict:
    return {
        "server": {"data_dir": data_dir},
        "paths": {
            "data_dir": data_dir,
            "records_dir": data_dir / "Records",
            "analysis_dir": data_dir / "AnalysisReports",
            "log_dir": data_dir / "Log",
        },
        "raw": raw or {},
    }


class RunAndStdioCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "data"
        self._orig_load = server_main.config.load
        self.raw_config: dict = {}
        server_main.config.load = lambda: _loaded_config(self.data_dir, self.raw_config)
        self.addCleanup(self._restore_config_load)

    def _restore_config_load(self):
        server_main.config.load = self._orig_load

    def test_run_executes_startup_cleanup_ai_and_backup_loop(self):
        import server.ai.automation as automation
        import server.hub.backup as backup

        with patch.object(automation, "clear_stale_running") as clear_run, patch.object(
            automation, "run_due_automatic_tasks"
        ) as run_due, patch.object(backup, "run_backup_if_due") as run_bak, patch(
            "server.ai.logging_config.configure_logging"
        ), patch("server.main.print"), patch(
            "server.main.time.sleep", side_effect=KeyboardInterrupt
        ):
            rc = server_main._command_run(argparse.Namespace())

        self.assertEqual(0, rc)
        clear_run.assert_called_once()
        run_due.assert_called_once()
        run_bak.assert_called_once_with(self.data_dir)

    def test_stdio_wires_callbacks_correctly(self):
        store = Store(self.data_dir / "Records")
        today = today_utc8()
        store.sync_today(
            "cb",
            entries=[{"ts": 1788652800000, "date": today, "text": "hello"}],
        )
        reports = self.data_dir / "AnalysisReports" / "Weekly"
        reports.mkdir(parents=True, exist_ok=True)
        (reports / "2026-07-06_to_2026-07-12.md").write_text("# 周报内容", encoding="utf-8")

        self.raw_config = {
            "model": {
                "name": "deepseek-chat",
                "model_id": "deepseek-chat",
                "api_url": "https://x",
                "api_key": "k",
            }
        }
        captured = {}

        def fake_serve_stdio(st, **kwargs):
            captured["store"] = st
            captured.update(kwargs)
            return 0

        with patch("server.main.hub_stdio.serve_stdio", side_effect=fake_serve_stdio), patch(
            "server.ai.logging_config.configure_logging"
        ):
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
        self.assertIn("tasks", st)
        self.assertEqual({"model": "deepseek-chat"}, captured["status_ai"]())

        # 会话期间配置变更应实时反映在 status 回调中
        self.raw_config = {
            "model": {
                "name": "deepseek-flash",
                "model_id": "deepseek-flash",
                "api_url": "https://x",
                "api_key": "k",
            }
        }
        self.assertEqual({"model": "deepseek-flash"}, captured["status_ai"]())


class MainDispatchTest(unittest.TestCase):
    def test_main_defaults_to_run_and_dispatches_stdio(self):
        with patch("server.main._command_run", return_value=7) as run:
            self.assertEqual(7, server_main.main([]))
        run.assert_called_once()
        with patch("server.main._command_stdio", return_value=0) as stdio:
            self.assertEqual(0, server_main.main(["stdio"]))
        stdio.assert_called_once()


if __name__ == "__main__":
    unittest.main()

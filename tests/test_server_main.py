"""服务端 CLI（server/main.py）：deploy / backup / import / report / parse_args 测试。"""

import argparse
import datetime
import io
import sys as _sys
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


class ServerMainDeployTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "data"
        self._orig_load = server_main.config.load
        server_main.config.load = lambda: _loaded_config(self.data_dir)

    def tearDown(self):
        server_main.config.load = self._orig_load
        self.tmp.cleanup()

    def test_render_systemd_for_source_and_zipapp(self):
        src = server_main._render_systemd("/usr/bin/python3", Path("/srv/myrecord"), user="ubuntu")
        self.assertIn("ExecStart=/usr/bin/python3 -m server.main run", src)
        self.assertIn("WorkingDirectory=/srv/myrecord", src)
        self.assertIn("User=ubuntu", src)
        self.assertNotIn("WantedBy=", src)

        pyz = Path("/home/my-record/MyRecord-server.pyz")
        zip_unit = server_main._render_systemd("/usr/bin/python3", pyz.parent, zipapp=pyz)
        self.assertIn("ExecStart=/usr/bin/python3 /home/my-record/MyRecord-server.pyz run", zip_unit)
        self.assertIn("WorkingDirectory=/home/my-record", zip_unit)
        self.assertNotIn("-m ", zip_unit)

    def test_resolve_deploy_user_prefers_explicit_then_sudo_user_then_root(self):
        with patch.dict("os.environ", {"SUDO_USER": "ubuntu"}, clear=False):
            self.assertEqual("alice", server_main._resolve_deploy_user("alice"))
            self.assertEqual("ubuntu", server_main._resolve_deploy_user(""))
        with patch.dict("os.environ", {"SUDO_USER": ""}, clear=False):
            self.assertEqual("root", server_main._resolve_deploy_user(""))

    def test_deploy_source_rejects_invalid_python_package_name(self):
        err = io.StringIO()
        with patch("server.main._package_name", return_value="myrecord-server"), patch(
            "sys.stderr", err
        ), patch("server.main.subprocess.run") as run:
            rc = server_main.main(["deploy"])
        self.assertEqual(2, rc)
        self.assertIn("连字符", err.getvalue())
        run.assert_not_called()

    def test_deploy_requires_root(self):
        err = io.StringIO()
        with patch("server.main.os.geteuid", return_value=1000, create=True), patch(
            "sys.stderr", err
        ), patch("server.main.subprocess.run") as run:
            rc = server_main.main(["deploy"])
        self.assertEqual(2, rc)
        self.assertIn("root", err.getvalue())
        run.assert_not_called()

    def test_deploy_zipapp_installs_single_service_without_venv_or_pip(self):
        server_unit = self.root / "systemd" / "myrecord-server.service"
        home = self.root / "my-record"
        home.mkdir()
        (home / ".venv").mkdir()
        pyz = home / "MyRecord-server.pyz"
        pyz.write_bytes(b"PK")
        out = io.StringIO()
        with patch("server.main.os.geteuid", return_value=0, create=True), patch(
            "server.main.config.zipapp_path", return_value=pyz
        ), patch("server.main.config.config_path", return_value=home / "config.yaml"), patch(
            "server.main._SYSTEMD_UNIT_PATH", server_unit
        ), patch("server.main._chown_tree"), patch("sys.stdout", out), patch(
            "server.main.subprocess.run"
        ) as run:
            rc = server_main.main(["deploy"])
        self.assertEqual(0, rc)
        summary = out.getvalue()
        self.assertIn("单文件 zipapp", summary)
        self.assertIn("旧虚拟环境", summary)
        self.assertIn("ssh.remote_dir", summary)
        self.assertIn("无端口监听", summary)
        unit_text = server_unit.read_text(encoding="utf-8")
        self.assertIn(f"{pyz.as_posix()} run", unit_text)
        self.assertEqual(
            [c.args[0] for c in run.call_args_list],
            [["systemctl", "daemon-reload"], ["systemctl", "start", "myrecord-server"]],
        )

    def test_deploy_redeploy_stops_existing_then_overwrites_and_starts(self):
        server_unit = self.root / "systemd" / "myrecord-server.service"
        server_unit.parent.mkdir(parents=True, exist_ok=True)
        server_unit.write_text("old-server", encoding="utf-8")
        with patch("server.main.os.geteuid", return_value=0, create=True), patch(
            "server.main._SYSTEMD_UNIT_PATH", server_unit
        ), patch("server.main._chown_tree"), patch("sys.stdout", io.StringIO()), patch(
            "server.main.subprocess.run"
        ) as run:
            rc = server_main.main(["deploy"])
        self.assertEqual(0, rc)
        self.assertEqual(
            [c.args[0] for c in run.call_args_list],
            [
                ["systemctl", "stop", "myrecord-server"],
                ["systemctl", "daemon-reload"],
                ["systemctl", "start", "myrecord-server"],
            ],
        )
        self.assertIn(f"{Path(_sys.executable).as_posix()} -m server.main run", server_unit.read_text(encoding="utf-8"))


class ServerMainApiStatusTests(unittest.TestCase):
    def test_api_status_messages(self):
        self.assertIn("未配置模型", server_main._api_config_status({}))
        self.assertIn("单一 model 对象", server_main._api_config_status({"models": [{"name": "m1"}]}))
        self.assertIn("api_key 为空", server_main._api_config_status({"model": {"name": "m1", "api_key": ""}}))
        ok = server_main._api_config_status({"model": {"model_id": "deepseek-chat", "api_key": "sk-x"}})
        self.assertIn("deepseek-chat", ok)
        self.assertIn("已配置 api_key", ok)


class ServerMainImportAndBackupAndReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "data"
        self._orig_load = server_main.config.load
        server_main.config.load = lambda: _loaded_config(self.data_dir)

    def tearDown(self):
        server_main.config.load = self._orig_load
        self.tmp.cleanup()

    def test_import_records_copies_valid_dates_only(self):
        src = self.root / "records-import"
        src.mkdir()
        legacy_content = "# 2024-01-01\n\n<summary>\n暂无今日总结。\n</summary>\n\n---\n## 原始记录流\n\n**08:00:** 旧记录\n"
        (src / "2024-01-01.md").write_text(legacy_content, encoding="utf-8")
        (src / "notes.md").write_text("不是日记", encoding="utf-8")

        with patch("sys.stdout", io.StringIO()):
            rc = server_main.main(["import", "--records", str(src)])
        self.assertEqual(0, rc)
        self.assertEqual(legacy_content, (self.data_dir / "Records" / "2024-01-01.md").read_text(encoding="utf-8"))
        self.assertFalse((self.data_dir / "Records" / "notes.md").exists())
        with patch("sys.stderr", io.StringIO()):
            self.assertEqual(2, server_main.main(["import", "--records", str(self.root / "nope")]))

    def test_backup_command_validates_keep_and_creates_archive(self):
        out_dir = self.root / "out"
        with patch("sys.stderr", io.StringIO()):
            self.assertEqual(2, server_main.main(["backup", "--dir", str(out_dir)]))
            self.assertEqual(2, server_main.main(["backup", "--dir", str(out_dir), "--keep", "0"]))
            self.assertEqual(2, server_main.main(["backup", "--dir", str(out_dir), "--keep", "-2"]))

        (self.data_dir / "Records").mkdir(parents=True)
        (self.data_dir / "Records" / "2026-07-14.md").write_text("# 2026-07-14\n", encoding="utf-8")
        out = io.StringIO()
        with patch("sys.stdout", out):
            self.assertEqual(0, server_main.main(["backup", "--dir", str(out_dir), "--keep", "2"]))
        self.assertIn("已备份", out.getvalue())
        self.assertEqual(1, len(list(out_dir.glob("MyRecord-data-*.tar.gz"))))

    def test_report_subcommand(self):
        with patch("sys.stderr", io.StringIO()):
            self.assertEqual(2, server_main.main(["report", "--kind", "weekly", "--date", "bad"]))
        with patch("server.config.get_model", return_value={"name": "mock"}), patch(
            "server.ai.reports.generate_analysis_report",
            return_value=("生成成功", True, Path("/tmp/r.md")),
        ) as gen, patch("builtins.print"):
            rc = server_main._command_report(argparse.Namespace(kind="weekly", date="2026-07-14"))
        self.assertEqual(0, rc)
        gen.assert_called_once_with("weekly", datetime.date(2026, 7, 14), {"name": "mock"})

        for removed in ("cert", "token"):
            with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                server_main.parse_args([removed])


if __name__ == "__main__":
    unittest.main()

"""服务端 CLI（server/main.py）：deploy / import / report / parse_args 子命令测试。"""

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


def _data_dir_config(data_dir: Path, raw: dict | None = None) -> dict:
    return {
        "server": {
            "data_dir": data_dir,
        },
        "raw": raw or {},
    }


class ServerMainDeployTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "data"
        self._orig_load = server_main.config.load
        server_main.config.load = lambda: _data_dir_config(self.data_dir)

    def tearDown(self):
        server_main.config.load = self._orig_load
        self.tmp.cleanup()

    def test_render_systemd_includes_interpreter_and_workdir_but_no_install(self):
        text = server_main._render_systemd("/usr/bin/python3", Path("/srv/myrecord"))
        self.assertIn("ExecStart=/usr/bin/python3 -m server.main run", text)
        self.assertIn("WorkingDirectory=/srv/myrecord", text)
        self.assertNotIn("WantedBy=", text)

    def test_render_systemd_uses_actual_package_name(self):
        with patch("server.main._package_name", return_value="backend"):
            text = server_main._render_systemd("/usr/bin/python3", Path("/srv/myrecord"))
        self.assertIn("ExecStart=/usr/bin/python3 -m backend.main run", text)

    def test_render_systemd_uses_custom_user(self):
        text = server_main._render_systemd(
            "/usr/bin/python3", Path("/srv/myrecord"), user="ubuntu"
        )
        self.assertIn("User=ubuntu", text)

    def test_render_systemd_for_zipapp_runs_pyz_directly(self):
        pyz = Path("/home/my-record/MyRecord-server.pyz")
        text = server_main._render_systemd(
            "/usr/bin/python3", pyz.parent, user="root", zipapp=pyz
        )
        self.assertIn("ExecStart=/usr/bin/python3 /home/my-record/MyRecord-server.pyz run", text)
        self.assertIn("WorkingDirectory=/home/my-record", text)
        self.assertNotIn("-m ", text)
        self.assertNotIn("WantedBy=", text)

    def test_deploy_zipapp_skips_venv_and_allows_hyphenated_directory(self):
        server_unit = self.root / "systemd" / "myrecord-server.service"
        home = self.root / "my-record"
        home.mkdir()
        (home / ".venv").mkdir()  # 旧虚拟环境存在时应给出清理提示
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
        self.assertIn(home.as_posix(), summary)
        self.assertIn("旧虚拟环境", summary)
        unit_text = server_unit.read_text(encoding="utf-8")
        self.assertIn(f"{pyz.as_posix()} run", unit_text)
        self.assertIn(f"WorkingDirectory={home.as_posix()}", unit_text)
        calls = [c.args[0] for c in run.call_args_list]
        self.assertEqual(
            calls,
            [
                ["systemctl", "daemon-reload"],
                ["systemctl", "start", "myrecord-server"],
            ],
        )

    def test_deploy_source_clean_venv_removes_existing_venv_before_bootstrap(self):
        fake_venv = self.root / "srv" / ".venv"
        fake_venv.mkdir(parents=True)
        (fake_venv / "stale.txt").write_text("old", encoding="utf-8")
        with patch("server.main.os.geteuid", return_value=0, create=True), patch(
            "server.main._SYSTEMD_UNIT_PATH", self.root / "x.service"
        ), patch("server.main._venv_dir", return_value=fake_venv), patch(
            "server.main._running_in_venv", return_value=False
        ), patch("sys.stdout", io.StringIO()), patch(
            "server.main.subprocess.run"
        ) as run:
            run.return_value.returncode = 0
            rc = server_main.main(["deploy", "--clean-venv"])
        self.assertEqual(0, rc)
        self.assertFalse(fake_venv.exists())
        calls = [c.args[0] for c in run.call_args_list]
        self.assertEqual([_sys.executable, "-m", "venv", fake_venv.as_posix()], calls[0])

    def test_resolve_deploy_user_prefers_explicit_then_sudo_user_then_root(self):
        with patch.dict("os.environ", {"SUDO_USER": "ubuntu"}, clear=False):
            self.assertEqual("alice", server_main._resolve_deploy_user("alice"))
            self.assertEqual("ubuntu", server_main._resolve_deploy_user(""))
        with patch.dict("os.environ", {"SUDO_USER": ""}, clear=False):
            self.assertEqual("root", server_main._resolve_deploy_user(""))

    def test_deploy_rejects_invalid_python_package_name(self):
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
            "sys.stdout", io.StringIO()
        ), patch("sys.stderr", err), patch("server.main.subprocess.run") as run:
            rc = server_main.main(["deploy"])
        self.assertEqual(2, rc)
        self.assertIn("root", err.getvalue())
        run.assert_not_called()

    def test_deploy_installs_server_and_prints_remote_dir_without_cert_or_token(self):
        server_unit = self.root / "systemd" / "myrecord-server.service"
        fake_venv = Path("/srv/myrecord/server/.venv")
        out = io.StringIO()
        with patch("server.main.os.geteuid", return_value=0, create=True), patch(
            "server.main._SYSTEMD_UNIT_PATH", server_unit
        ), patch("server.main._venv_dir", return_value=fake_venv), patch(
            "server.main._running_in_venv", return_value=True
        ), patch("server.main._chown_tree"), patch("sys.stdout", out), patch(
            "server.main.subprocess.run"
        ) as run:
            rc = server_main.main(["deploy"])
        self.assertEqual(0, rc)

        summary = out.getvalue()
        self.assertIn("部署完成", summary)
        self.assertIn("虚拟环境", summary)
        self.assertIn("服务目录", summary)
        self.assertIn("ssh.remote_dir", summary)
        self.assertIn("API 配置", summary)
        self.assertIn("无端口监听", summary)
        self.assertIn("数据备份", summary)
        self.assertNotIn("自签证书", summary)
        self.assertNotIn("链接凭证", summary)

        calls = [c.args[0] for c in run.call_args_list]
        venv_py = (fake_venv / "bin" / "python").as_posix()
        reqs = (Path(server_main.__file__).resolve().parent / "requirements.txt").as_posix()
        self.assertEqual(
            calls,
            [
                [_sys.executable, "-m", "venv", fake_venv.as_posix()],
                [venv_py, "-m", "pip", "install", "-r", reqs],
                ["systemctl", "daemon-reload"],
                ["systemctl", "start", "myrecord-server"],
            ],
        )

    def test_deploy_redeploy_stops_existing_then_overwrites_and_starts(self):
        server_unit = self.root / "systemd" / "myrecord-server.service"
        server_unit.parent.mkdir(parents=True, exist_ok=True)
        server_unit.write_text("old-server", encoding="utf-8")
        fake_venv = Path("/srv/myrecord/server/.venv")
        with patch("server.main.os.geteuid", return_value=0, create=True), patch(
            "server.main._SYSTEMD_UNIT_PATH", server_unit
        ), patch("server.main._venv_dir", return_value=fake_venv), patch(
            "server.main._running_in_venv", return_value=True
        ), patch("server.main._chown_tree"), patch("sys.stdout", io.StringIO()), patch(
            "server.main.subprocess.run"
        ) as run:
            rc = server_main.main(["deploy"])
        self.assertEqual(0, rc)
        calls = [c.args[0] for c in run.call_args_list]
        venv_py = (fake_venv / "bin" / "python").as_posix()
        reqs = (Path(server_main.__file__).resolve().parent / "requirements.txt").as_posix()
        self.assertEqual(
            calls,
            [
                [_sys.executable, "-m", "venv", fake_venv.as_posix()],
                [venv_py, "-m", "pip", "install", "-r", reqs],
                ["systemctl", "stop", "myrecord-server"],
                ["systemctl", "daemon-reload"],
                ["systemctl", "start", "myrecord-server"],
            ],
        )

    def test_deploy_bootstraps_into_venv_when_not_in_venv(self):
        fake_venv = Path("/srv/myrecord/server/.venv")
        out = io.StringIO()
        with patch("server.main.os.geteuid", return_value=0, create=True), patch(
            "server.main._SYSTEMD_UNIT_PATH", self.root / "x.service"
        ), patch("server.main._venv_dir", return_value=fake_venv), patch(
            "server.main._running_in_venv", return_value=False
        ), patch("sys.stdout", out), patch("server.main.subprocess.run") as run:
            run.return_value.returncode = 0
            rc = server_main.main(["deploy"])
        self.assertEqual(0, rc)
        calls = [c.args[0] for c in run.call_args_list]
        venv_py = (fake_venv / "bin" / "python").as_posix()
        self.assertEqual(
            calls,
            [
                [_sys.executable, "-m", "venv", fake_venv.as_posix()],
                [venv_py, "-m", "server.main", "deploy"],
            ],
        )


class ServerMainApiStatusTests(unittest.TestCase):
    def test_api_status_no_model(self):
        self.assertIn("未配置模型", server_main._api_config_status({}))

    def test_api_status_legacy_models_list_warns(self):
        self.assertIn("单一 model 对象", server_main._api_config_status({"models": [{"name": "m1"}]}))

    def test_api_status_model_without_key(self):
        raw = {"model": {"name": "m1", "api_key": ""}}
        self.assertIn("api_key 为空", server_main._api_config_status(raw))

    def test_api_status_model_with_key(self):
        raw = {"model": {"model_id": "deepseek-chat", "api_key": "sk-x"}}
        status = server_main._api_config_status(raw)
        self.assertIn("deepseek-chat", status)
        self.assertIn("已配置 api_key", status)


class ServerMainImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "data"
        self._orig_load = server_main.config.load
        server_main.config.load = lambda: _data_dir_config(self.data_dir)

    def tearDown(self):
        server_main.config.load = self._orig_load
        self.tmp.cleanup()

    def test_import_records_copies_files_whole(self):
        src = self.root / "records-import"
        src.mkdir()
        legacy_content = (
            "# 2024-01-01\n\n<summary>\n暂无今日总结。\n</summary>\n\n---\n"
            "## 原始记录流\n\n**08:00:** 旧记录\n"
        )
        (src / "2024-01-01.md").write_text(legacy_content, encoding="utf-8")
        (src / "notes.md").write_text("不是日记", encoding="utf-8")

        with patch("sys.stdout", io.StringIO()):
            rc = server_main.main(["import", "--records", str(src)])
        self.assertEqual(0, rc)

        store = Store(self.data_dir / "Records")
        self.assertEqual(0, len(store.today_state()["entries"]))
        rendered = (self.data_dir / "Records" / "2024-01-01.md").read_text(encoding="utf-8")
        self.assertEqual(legacy_content, rendered)
        self.assertFalse((self.data_dir / "Records" / "notes.md").exists())

    def test_import_preserves_today_file(self):
        src = self.root / "records-import-today"
        src.mkdir()
        today = today_utc8()
        today_content = f"# {today}\n\n<summary>\n今日总结\n</summary>\n\n---\n## 原始记录流\n\n**10:00:** 今天\n"
        (src / f"{today}.md").write_text(today_content, encoding="utf-8")
        with patch("sys.stdout", io.StringIO()):
            rc = server_main.main(["import", "--records", str(src)])
        self.assertEqual(0, rc)
        self.assertEqual(today_content, (self.data_dir / "Records" / f"{today}.md").read_text(encoding="utf-8"))

    def test_import_missing_directory_returns_error(self):
        with patch("sys.stderr", io.StringIO()):
            rc = server_main.main(["import", "--records", str(self.root / "nope")])
        self.assertEqual(2, rc)


class ServerMainReportTests(unittest.TestCase):
    def test_report_rejects_invalid_date(self):
        with patch("sys.stderr", io.StringIO()):
            rc = server_main.main(["report", "--kind", "weekly", "--date", "not-a-date"])
        self.assertEqual(2, rc)

    def test_report_generates_weekly_overwrites_same_path(self):
        with patch("server.ai.settings.ModelConfig.get_model", return_value={"name": "mock"}), patch(
            "server.ai.analysis.generate_analysis_report",
            return_value=("生成成功", True, Path("/tmp/r.md")),
        ) as gen, patch("builtins.print"):
            rc = server_main._command_report(argparse.Namespace(kind="weekly", date="2026-07-14"))
        self.assertEqual(0, rc)
        gen.assert_called_once_with("weekly", datetime.date(2026, 7, 14), {"name": "mock"})

    def test_report_failures_return_nonzero(self):
        with patch("server.ai.settings.ModelConfig.get_model", return_value={"name": "mock"}), patch(
            "server.ai.analysis.generate_analysis_report",
            return_value=("分析失败", False, None),
        ), patch("builtins.print"):
            rc = server_main._command_report(argparse.Namespace(kind="monthly", date="2026-07-14"))
        self.assertEqual(1, rc)


class ServerMainSubcommandsTest(unittest.TestCase):
    def test_cert_and_token_commands_removed(self):
        for removed in ("cert", "token"):
            with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                server_main.parse_args([removed])

    def test_stdio_and_backup_subcommands_accepted(self):
        self.assertEqual("stdio", server_main.parse_args(["stdio"]).command)
        bak = server_main.parse_args(["backup", "--dir", "/tmp/b", "--keep", "3"])
        self.assertEqual("backup", bak.command)
        self.assertEqual("/tmp/b", bak.dir)
        self.assertEqual(3, bak.keep)

    def test_backup_command_creates_archive_and_handles_missing_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            out_dir = root / "out"
            with patch.object(
                server_main.config,
                "load",
                return_value=_data_dir_config(data_dir),
            ):
                with patch("sys.stderr", io.StringIO()):
                    self.assertEqual(2, server_main.main(["backup", "--dir", str(out_dir)]))
                (data_dir / "Records").mkdir(parents=True)
                (data_dir / "Records" / "2026-07-14.md").write_text("# 2026-07-14\n", encoding="utf-8")
                out = io.StringIO()
                with patch("sys.stdout", out):
                    self.assertEqual(0, server_main.main(["backup", "--dir", str(out_dir), "--keep", "2"]))
                self.assertIn("已备份", out.getvalue())
                self.assertEqual(1, len(list(out_dir.glob("MyRecord-data-*.tar.gz"))))

    def test_analysis_exports_symbols_used_by_main(self):
        import server.ai.analysis as analysis

        for name in (
            "_purge_empty_placeholder_days",
            "run_due_automatic_tasks",
            "automation_status_snapshot",
            "generate_analysis_report",
        ):
            self.assertTrue(callable(getattr(analysis, name, None)))


if __name__ == "__main__":
    unittest.main()

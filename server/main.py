"""服务端 CLI：后台 AI/备份常驻（run）、SSH stdio 同步会话（stdio）、备份、导入、手动报告、一键部署。

服务端不监听任何网络端口、不做 TLS/Token 鉴权；数据同步完全由客户端通过 SSH 调起
`stdio` 子命令走 stdin/stdout JSON-Lines 完成。生产推荐单文件 `MyRecord-server.pyz`
（零 `.venv`、零 `pip`），同时保留源码目录直接调试能力。
"""

import argparse
import datetime
import os
import subprocess
import sys
import time
from pathlib import Path

from . import config
from .hub import backup as hub_backup
from .hub import stdio as hub_stdio
from .hub.atomic_write import atomic_write
from .hub.store import Store


_SYSTEMD_UNIT_PATH = Path("/etc/systemd/system/myrecord-server.service")


def _make_stdio_callbacks(paths: dict, raw_config: dict) -> dict:
    """构造供 stdio 会话使用的报告读取、自动任务状态与 AI 模型信息回调。"""
    from .ai import automation as ai_automation

    analysis_dir = Path(paths["analysis_dir"])
    records_dir = Path(paths["records_dir"])

    def list_reports(kind: str) -> list[str]:
        if not analysis_dir.exists():
            return []
        base_resolved = analysis_dir.resolve()
        prefix = (analysis_dir / (kind or "").strip("/")).resolve()
        if not prefix.is_relative_to(base_resolved) or not prefix.is_dir():
            return []
        return sorted(path.relative_to(base_resolved).as_posix() for path in prefix.rglob("*.md"))

    def read_report(rel: str) -> str | None:
        target = (analysis_dir / rel).resolve()
        if not target.is_relative_to(analysis_dir.resolve()) or not target.is_file():
            return None
        try:
            return target.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None

    def automation_status() -> dict:
        return ai_automation.automation_status_snapshot(
            analysis_dir, records_dir=records_dir, raw_config=raw_config
        )

    def status_ai() -> dict:
        try:
            model = config.get_model(raw_config)
            label = str(model.get("name") or model.get("model_id") or "").strip()
        except Exception:
            label = ""
        return {"model": label}

    return {
        "list_reports": list_reports,
        "read_report": read_report,
        "automation_status": automation_status,
        "status_ai": status_ai,
    }


def _command_run(args: argparse.Namespace) -> int:
    """后台常驻服务：仅执行 AI 自动任务调度与每周自动备份（无网络端口监听）。"""
    cfg = config.load()
    paths = cfg["paths"]
    data_dir = Path(paths["data_dir"])
    data_dir.mkdir(parents=True, exist_ok=True)

    from .ai import automation as ai_automation
    from .ai import logging_config as ai_logging

    ai_logging.configure_logging(paths["log_dir"])
    ai_automation.purge_empty_placeholder_days(records_dir=paths["records_dir"])
    ai_automation.clear_stale_running(analysis_dir=paths["analysis_dir"])

    print(
        f"MyRecord 服务端后台调度已启动（无网络监听，同步经 SSH stdio），数据目录：{data_dir}",
        flush=True,
    )
    try:
        while True:
            try:
                ai_automation.run_due_automatic_tasks()
            except Exception:
                pass
            try:
                hub_backup.run_backup_if_due(data_dir)
            except Exception:
                pass
            time.sleep(60)
    except KeyboardInterrupt:
        pass
    return 0


def _command_stdio(args: argparse.Namespace) -> int:
    """SSH 同步会话入口：通过 stdin/stdout 运行 JSON-Lines 同步协议（零端口暴露）。"""
    cfg = config.load()
    paths = cfg["paths"]
    Path(paths["data_dir"]).mkdir(parents=True, exist_ok=True)
    store = Store(paths["records_dir"])

    from .ai import logging_config as ai_logging

    ai_logging.configure_logging(paths["log_dir"])
    callbacks = _make_stdio_callbacks(paths, cfg["raw"])
    return hub_stdio.serve_stdio(store, **callbacks)


def _command_import(args: argparse.Namespace) -> int:
    """导入既有 Records：**整文件拷贝**，不做解析/重排。"""
    source = Path(args.records).resolve()
    if not source.is_dir():
        print(f"目录不存在: {source}", file=sys.stderr)
        return 2
    records_dir = Path(config.load()["paths"]["records_dir"])
    records_dir.mkdir(parents=True, exist_ok=True)
    total = 0
    skipped = 0
    for path in sorted(source.glob("*.md")):
        date = path.stem
        try:
            datetime.date.fromisoformat(date)
        except ValueError:
            skipped += 1
            continue
        atomic_write(records_dir / f"{date}.md", path.read_text(encoding="utf-8"))
        total += 1
    print(f"导入完成：整文件拷贝 {total} 个 Records（来自 {source}）；跳过 {skipped} 个非法日期文件。")
    return 0


def _command_report(args: argparse.Namespace) -> int:
    """手动生成周报 / 月报（与自动任务同一流程、同一报告路径，直接覆盖）。"""
    from .ai.reports import generate_analysis_report

    try:
        anchor = datetime.date.fromisoformat(args.date)
    except ValueError:
        print(f"无效日期: {args.date}（应为 YYYY-MM-DD）", file=sys.stderr)
        return 2
    try:
        model = config.get_model()
    except Exception as error:
        print(f"模型配置无效: {error}", file=sys.stderr)
        return 2
    message, success, path = generate_analysis_report(args.kind, anchor, model)
    print(message)
    if success and path:
        print(f"报告已生成: {path}")
        return 0
    return 1


def _command_backup(args: argparse.Namespace) -> int:
    """手动把整个数据目录打包为 gzip tar 快照并只保留最近 N 份。"""
    raw_keep = getattr(args, "keep", hub_backup.DEFAULT_KEEP)
    keep = hub_backup.DEFAULT_KEEP if raw_keep is None else int(raw_keep)
    if keep < 1:
        print(f"无效的保留份数 --keep {keep}（必须为 >= 1 的整数）", file=sys.stderr)
        return 2
    data_dir = Path(config.load()["paths"]["data_dir"])
    backup_dir = Path(args.dir) if getattr(args, "dir", None) else None
    try:
        archive = hub_backup.create_backup(data_dir, backup_dir, keep=keep)
    except FileNotFoundError as error:
        print(str(error), file=sys.stderr)
        return 2
    except Exception as error:
        print(f"备份失败: {error}", file=sys.stderr)
        return 1
    print(f"已备份: {archive}（保留最近 {keep} 份）")
    return 0


# ---------- 一键 systemd 部署（单路径，无复杂 venv 自举） ----------


def _package_dir() -> Path:
    return Path(__file__).resolve().parent


def _package_name() -> str:
    return _package_dir().name


def _systemd_arg(path: str | Path) -> str:
    text = Path(path).as_posix()
    return f'"{text}"' if " " in text else text


def _resolve_deploy_user(explicit_user: str = "") -> str:
    """推导 systemd 运行用户：优先 --user，其次 SUDO_USER，否则 root（与 SSH 用户保持一致）。"""
    explicit = str(explicit_user or "").strip()
    if explicit:
        return explicit
    return str(os.environ.get("SUDO_USER") or "").strip() or "root"


def _chown_tree(path: Path, user: str) -> None:
    if user == "root" or not path.exists():
        return
    try:
        import pwd

        entry = pwd.getpwnam(user)
    except (ImportError, KeyError):
        return
    uid, gid = entry.pw_uid, entry.pw_gid
    for root, dirs, files in os.walk(path):
        try:
            os.chown(root, uid, gid)
        except OSError:
            pass
        for name in (*dirs, *files):
            try:
                os.chown(Path(root) / name, uid, gid)
            except OSError:
                pass


def _render_systemd(
    interpreter: str,
    workdir: Path,
    *,
    user: str = "root",
    zipapp: Path | None = None,
) -> str:
    """渲染 systemd 单元：仅运行后台 AI 调度与每周自动备份（无网络端口监听）。"""
    if zipapp is not None:
        exec_start = f"{_systemd_arg(interpreter)} {_systemd_arg(zipapp)} run"
    else:
        exec_start = f"{_systemd_arg(interpreter)} -m {_package_name()}.main run"
    return (
        "[Unit]\n"
        "Description=MyRecord server scheduler (AI reports + weekly backup)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_start}\n"
        f"WorkingDirectory={workdir.as_posix()}\n"
        "Restart=on-failure\n"
        "RestartSec=3\n"
        f"User={user}\n"
    )


def _api_config_status(raw: dict) -> str:
    if not isinstance(raw, dict):
        return "未配置模型（创建 config.yaml 并填入 model.api_key）"
    if "models" in raw and "model" not in raw:
        return "配置格式已变更：请把旧版 models 列表改为单一 model 对象"
    model = raw.get("model")
    if not isinstance(model, dict):
        return "未配置模型（创建 config.yaml 并填入 model.api_key）"
    name = str(model.get("name") or model.get("model_id") or "未命名").strip()
    if not str(model.get("api_key") or "").strip():
        return f"模型 {name} 的 api_key 为空，AI 暂不可用"
    return f"模型 {name} 已配置 api_key，AI 可用"


def _command_deploy(args: argparse.Namespace) -> int:
    """一键安装并启动单个 systemd 后台调度服务（需 root，仅 Linux）。

    - 单文件 MyRecord-server.pyz（推荐）：零 `.venv`、零 `pip`、任意目录名直接注册；
    - 源码目录：直接使用当前 Python 解释器注册（要求已安装 pyyaml 且目录为合法包名）。
    """
    archive = config.zipapp_path()
    if archive is None:
        pkg = _package_name()
        if not pkg.isidentifier():
            print(
                f"[!] 源码目录名 `{pkg}` 不是合法的 Python 包名（不能含连字符 `-` 或空格）。\n"
                "    请改用下划线命名，或直接使用单文件 MyRecord-server.pyz（无目录名限制）。",
                file=sys.stderr,
            )
            return 2

    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        cmd_hint = (
            f"sudo python3 {archive} deploy"
            if archive is not None
            else f"sudo python3 -m {_package_name()}.main deploy"
        )
        print(f"[!] 需要 root 权限：请用 sudo 运行，例如：{cmd_hint}", file=sys.stderr)
        return 2

    try:
        cfg = config.load()
    except ImportError:
        print(
            "[!] 当前 Python 环境缺少唯一依赖 pyyaml。\n"
            "    请改用免依赖的单文件 MyRecord-server.pyz，或先执行 `pip install pyyaml`。",
            file=sys.stderr,
        )
        return 2

    service_user = _resolve_deploy_user(getattr(args, "user", ""))
    service_home = archive.parent if archive is not None else _package_dir()
    workdir = archive.parent if archive is not None else _package_dir().parent
    config_missing = not config.config_path().is_file()
    if config_missing:
        print("[!] 未找到服务端 config.yaml：服务将以默认配置运行（无 AI 能力）。")

    data_dir = Path(cfg["paths"]["data_dir"])
    data_dir.mkdir(parents=True, exist_ok=True)
    if service_user != "root":
        _chown_tree(data_dir, service_user)
        backup_dir = hub_backup.default_backup_dir()
        if backup_dir.exists():
            _chown_tree(backup_dir, service_user)

    server_dest = _SYSTEMD_UNIT_PATH
    server_dest.parent.mkdir(parents=True, exist_ok=True)
    redeployed = server_dest.exists()
    if redeployed:
        print("检测到已部署的同名服务：先关停旧服务，再覆盖新单元并重新启动。")
        subprocess.run(["systemctl", "stop", "myrecord-server"], check=False)

    server_dest.write_text(
        _render_systemd(sys.executable, workdir, user=service_user, zipapp=archive),
        encoding="utf-8",
    )
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "start", "myrecord-server"], check=True)

    mode_desc = (
        f"单文件 zipapp {archive.as_posix()}（零 .venv / 零 pip）"
        if archive is not None
        else f"源码目录（解释器 {sys.executable}）"
    )
    backup_cmd = (
        f"python3 {archive.as_posix()} backup"
        if archive is not None
        else f"{sys.executable} -m {_package_name()}.main backup"
    )
    print("\n================ 部署完成 ================")
    print(f"· 运行形态 ：{mode_desc}")
    print(f"· 服务目录 ：{service_home.as_posix()}")
    print("  （客户端 config.yaml 的 ssh.remote_dir 请填写此路径）")
    print(f"· 运行用户 ：{service_user}（请使用同一用户通过 SSH 连接同步）")
    print(f"· API 配置 ：{_api_config_status(cfg.get('raw'))}")
    print(
        f"· 服务部署 ：已{'覆盖并重新启动' if redeployed else '写入并启动'} "
        "myrecord-server（全机仅此 1 个后台服务，无端口监听，不启用开机自启动）"
    )
    print("· 数据备份 ：每周自动备份已内置（Python 标准库 tarfile，默认备份到 backups/，")
    print(f"  保留最近 7 份；手动备份可执行 {backup_cmd}）")
    if archive is not None and (service_home / ".venv").exists():
        print(
            f"· 清理提示 ：检测到旧虚拟环境 {(service_home / '.venv').as_posix()}，"
            "单文件模式已不再需要，可按需删除。"
        )
    if config_missing:
        print("· 配置提醒 ：未找到 config.yaml，请写入配置并填入 model.api_key 后 restart。")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="server")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="启动后台 AI 调度与自动备份（无网络监听）")
    sub.add_parser("stdio", help="通过 stdin/stdout 运行 SSH 同步会话")
    bak = sub.add_parser("backup", help="立即打包备份整个 data 目录（内置 tarfile）")
    bak.add_argument("--dir", default=None, help="备份输出目录（默认：<服务目录>/backups）")
    bak.add_argument(
        "--keep",
        type=int,
        default=hub_backup.DEFAULT_KEEP,
        help=f"最多保留的历史备份份数（默认：{hub_backup.DEFAULT_KEEP}）",
    )
    imp = sub.add_parser("import", help="导入 Records 目录")
    imp.add_argument("--records", required=True)
    rep = sub.add_parser("report", help="手动生成周报/月报（同一流程，直接覆盖）")
    rep.add_argument("--kind", required=True, choices=["weekly", "monthly"])
    rep.add_argument(
        "--date",
        required=True,
        help="周/月内任一天，按该日期所在自然周/月确定范围 (YYYY-MM-DD)",
    )
    dep = sub.add_parser("deploy", help="一键安装并启动 systemd 后台服务（需 root）")
    dep.add_argument(
        "--user",
        default="",
        help="指定 systemd 服务运行用户（默认沿用 SUDO_USER，无则 root；应与 SSH 登录用户一致）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    command = args.command or "run"
    if command == "run":
        return _command_run(args)
    if command == "stdio":
        return _command_stdio(args)
    if command == "backup":
        return _command_backup(args)
    if command == "import":
        return _command_import(args)
    if command == "report":
        return _command_report(args)
    if command == "deploy":
        return _command_deploy(args)
    print(f"未知命令: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

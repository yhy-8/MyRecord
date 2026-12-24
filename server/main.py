"""服务端 CLI：后台 AI/备份常驻（run）、SSH stdio 同步会话（stdio）、备份、导入、手动报告、一键部署。

服务端不监听任何网络端口，不做 TLS/Token 鉴权；数据同步完全由客户端通过 SSH 调起
`stdio` 子命令走 stdin/stdout JSON-Lines 完成。支持单文件 zipapp（MyRecord-server.pyz，
零 `.venv`、零额外依赖）与源码目录两种运行形态。
"""

import argparse
import datetime
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import config
from .hub import backup as hub_backup
from .hub import stdio as hub_stdio
from .hub.atomic_write import atomic_write
from .hub.store import Store


def _store(data_dir: Path) -> tuple[Store, Path]:
    data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(data_dir / "Records")
    return store, data_dir


def _make_stdio_callbacks(data_dir: Path) -> dict:
    """构造供 stdio 会话使用的报告读取、自动任务状态与 AI 模型信息回调。"""
    from .ai import analysis as ai_analysis
    from .ai import settings as ai_settings

    def list_reports(kind: str) -> list[str]:
        base = data_dir / "AnalysisReports"
        if not base.exists():
            return []
        base_resolved = base.resolve()
        prefix = (base / (kind or "").strip("/")).resolve()
        if not prefix.is_relative_to(base_resolved) or not prefix.is_dir():
            return []
        return sorted(
            path.relative_to(base_resolved).as_posix() for path in prefix.rglob("*.md")
        )

    def read_report(rel: str) -> str | None:
        base = data_dir / "AnalysisReports"
        target = (base / rel).resolve()
        if not target.is_relative_to(base.resolve()) or not target.is_file():
            return None
        try:
            return target.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None

    def automation_status() -> dict:
        return ai_analysis.automation_status_snapshot(data_dir / "AnalysisReports")

    def status_ai() -> dict:
        try:
            model = ai_settings.ModelConfig.get_model()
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
    """后台常驻服务：仅执行 AI 自动任务调度与每周自动备份（不监听任何网络端口）。"""
    cfg = config.load()
    server_cfg = cfg["server"]
    _, data_dir = _store(Path(server_cfg["data_dir"]))

    from .ai import analysis as ai_analysis
    from .ai import logging_config as ai_logging

    ai_logging.configure_logging()
    ai_analysis._purge_empty_placeholder_days()

    print(
        f"MyRecord 服务端后台调度已启动（无网络监听，同步经 SSH stdio），数据目录：{data_dir}",
        flush=True,
    )
    try:
        while True:
            try:
                ai_analysis.run_due_automatic_tasks()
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
    server_cfg = cfg["server"]
    store, data_dir = _store(Path(server_cfg["data_dir"]))

    from .ai import logging_config as ai_logging

    ai_logging.configure_logging()
    callbacks = _make_stdio_callbacks(data_dir)
    return hub_stdio.serve_stdio(store, **callbacks)


def _command_import(args: argparse.Namespace) -> int:
    """导入既有 Records：**整文件拷贝**，不做解析/重排。"""
    source = Path(args.records).resolve()
    if not source.is_dir():
        print(f"目录不存在: {source}", file=sys.stderr)
        return 2
    _, data_dir = _store(Path(config.load()["server"]["data_dir"]))
    records_dir = data_dir / "Records"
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
        content = path.read_text(encoding="utf-8")
        atomic_write(records_dir / f"{date}.md", content)  # 原样拷贝（含旧格式）
        total += 1
    print(
        f"导入完成：整文件拷贝 {total} 个 Records（来自 {source}）；"
        f"跳过 {skipped} 个非法日期文件。"
    )
    return 0


def _command_report(args: argparse.Namespace) -> int:
    """手动生成周报 / 月报（与自动任务同一流程、同一报告路径，直接覆盖）。"""
    from .ai import settings as ai_settings
    from .ai.analysis import generate_analysis_report

    kind = args.kind
    try:
        anchor = datetime.date.fromisoformat(args.date)
    except ValueError:
        print(f"无效日期: {args.date}（应为 YYYY-MM-DD）", file=sys.stderr)
        return 2
    try:
        model = ai_settings.ModelConfig.get_model()
    except Exception as error:
        print(f"模型配置无效: {error}", file=sys.stderr)
        return 2
    message, success, path = generate_analysis_report(kind, anchor, model)
    print(message)
    if success and path:
        print(f"报告已生成: {path}")
        return 0
    return 1


def _command_backup(args: argparse.Namespace) -> int:
    """手动把整个数据目录打包为 gzip tar 快照并只保留最近 N 份。"""
    cfg = config.load()
    data_dir = Path(cfg["server"]["data_dir"])
    backup_dir = Path(args.dir) if getattr(args, "dir", None) else None
    keep = int(getattr(args, "keep", hub_backup.DEFAULT_KEEP) or hub_backup.DEFAULT_KEEP)
    try:
        archive = hub_backup.create_backup(data_dir, backup_dir, keep=keep)
    except FileNotFoundError as error:
        print(str(error), file=sys.stderr)
        return 2
    except Exception as error:
        print(f"备份失败: {error}", file=sys.stderr)
        return 1
    print(f"已备份: {archive}（保留最近 {max(1, keep)} 份）")
    return 0


_SYSTEMD_UNIT_PATH = Path("/etc/systemd/system/myrecord-server.service")


def _package_dir() -> Path:
    """源码模式下服务端包所在目录（默认 server/，重命名后自动跟随）。"""
    return Path(__file__).resolve().parent


def _venv_dir() -> Path:
    """源码模式虚拟环境目录：<服务文件夹>/.venv（单文件 zipapp 模式不使用）。"""
    return _package_dir() / ".venv"


def _venv_python() -> Path:
    """源码模式虚拟环境中的 python 解释器（Linux 下位于 .venv/bin/python）。"""
    return _venv_dir() / "bin" / "python"


def _running_in_venv(venv_dir: Path) -> bool:
    """当前解释器是否运行在目标 venv 内。"""
    return Path(sys.prefix).resolve() == venv_dir.resolve()


def _package_name() -> str:
    """源码模式下服务包实际文件夹名，即 `python -m <名称>.main` 所用的包名。"""
    return _package_dir().name


def _systemd_arg(path: str | Path) -> str:
    text = Path(path).as_posix()
    return f'"{text}"' if " " in text else text


def _resolve_deploy_user(explicit_user: str = "") -> str:
    """推导 systemd 服务的运行用户：优先 --user，其次 sudo 调用者 SUDO_USER，否则 root。

    使 systemd 后台调度进程与 SSH 登录用户保持一致，避免 root 写入的锁文件/日记/日志
    导致普通 SSH 用户同步时遇到 PermissionError。
    """
    explicit = str(explicit_user or "").strip()
    if explicit:
        return explicit
    sudo_user = str(os.environ.get("SUDO_USER") or "").strip()
    return sudo_user or "root"


def _chown_tree(path: Path, user: str) -> None:
    """把目录及内部文件归属调整为目标服务用户（仅在非 root 且 POSIX 下执行）。"""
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
    """按 config.raw 给出单一模型 api_key 是否就绪的简短描述（不泄露密钥）。"""
    if not isinstance(raw, dict):
        return "未配置模型（复制 config.example.yaml 为 config.yaml 并填入 model.api_key）"
    if "models" in raw and "model" not in raw:
        return "配置格式已变更：请把旧版 models 列表改为单一 model 对象"
    model = raw.get("model")
    if not isinstance(model, dict):
        return "未配置模型（复制 config.example.yaml 为 config.yaml 并填入 model.api_key）"
    name = str(model.get("name") or model.get("model_id") or "未命名").strip()
    if not str(model.get("api_key") or "").strip():
        return f"模型 {name} 的 api_key 为空，AI 暂不可用"
    return f"模型 {name} 已配置 api_key，AI 可用"


def _deploy_zipapp(args: argparse.Namespace, archive: Path) -> int:
    """单文件 zipapp 一键部署：零 `.venv`、零 `pip`、无目录名限制。"""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        print(
            f"[!] 需要 root 权限：请用 sudo 运行，例如：sudo python3 {archive} deploy",
            file=sys.stderr,
        )
        return 2
    service_user = _resolve_deploy_user(getattr(args, "user", ""))
    service_home = archive.parent
    config_missing = not config.config_path().is_file()
    if config_missing:
        print("[!] 未找到服务端 config.yaml：服务将以默认配置运行（无 AI 能力）。")
        print(f"    请在 {service_home} 下创建 config.yaml 并填入 model.api_key。")
    cfg = config.load()
    data_dir = Path(cfg["server"]["data_dir"])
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
        _render_systemd(sys.executable, service_home, user=service_user, zipapp=archive),
        encoding="utf-8",
    )
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "start", "myrecord-server"], check=True)
    api_status = _api_config_status(cfg.get("raw"))
    print("\n================ 部署完成 ================")
    print(f"· 运行形态 ：单文件 zipapp {archive.as_posix()}（无需 .venv / pip）")
    print(f"· 服务目录 ：{service_home.as_posix()}")
    print("  （客户端 client/config.yaml 的 ssh.remote_dir 请填写此路径）")
    print(f"· 运行用户 ：{service_user}（请使用同一用户通过 SSH 连接同步）")
    print(f"· API 配置 ：{api_status}")
    print(
        f"· 服务部署 ：已{'覆盖并重新启动' if redeployed else '写入并启动'} "
        "myrecord-server（全机仅此 1 个后台服务，无端口监听，不启用开机自启动）"
    )
    print("· 数据备份 ：每周自动备份已内置（Python 标准库 tarfile，默认备份到 backups/，")
    print(f"  保留最近 7 份；手动备份可执行 python3 {archive.as_posix()} backup）")
    if (service_home / ".venv").exists():
        print(
            f"· 清理提示 ：检测到旧虚拟环境 {(service_home / '.venv').as_posix()}，"
            "单文件模式已不再需要，可按需删除。"
        )
    if config_missing:
        print("· 配置提醒 ：未找到 config.yaml，服务以默认配置（无 AI）运行；")
        print("  写入 config.yaml 并填入 model.api_key 后 restart 即可。")
    return 0


def _command_deploy(args: argparse.Namespace) -> int:
    """一键安装并启动 systemd 后台调度服务（需 root，仅 Linux）。

    服务端只挂这 1 个后台服务，不暴露任何网络端口、不做任何 SSH 配置；客户端通过 SSH
    直接拉起本目录下的 `stdio` 子命令同步数据。
    - 单文件 MyRecord-server.pyz：零 `.venv` 直接注册 systemd 并启动；
    - 源码目录：自建 `<服务文件夹>/.venv` 并安装唯一依赖 `pyyaml` 后注册启动。
    """
    archive = config.zipapp_path()
    if archive is not None:
        return _deploy_zipapp(args, archive)

    pkg = _package_name()
    if not pkg.isidentifier():
        print(
            f"[!] 服务目录名 `{pkg}` 不是合法的 Python 包名（例如不能含连字符 `-` 或空格）。\n"
            "    请改用字母/数字/下划线命名（如 myrecord_server）后再执行 deploy，\n"
            "    或改用单文件 MyRecord-server.pyz（无目录名限制）。",
            file=sys.stderr,
        )
        return 2
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        print(
            f"[!] 需要 root 权限：请用 sudo 运行，例如：sudo python -m {pkg}.main deploy",
            file=sys.stderr,
        )
        return 2
    service_user = _resolve_deploy_user(getattr(args, "user", ""))
    clean_venv = bool(getattr(args, "clean_venv", False))
    venv_dir = _venv_dir()
    venv_py = _venv_python()
    if not _running_in_venv(venv_dir):
        if clean_venv and venv_dir.exists():
            print(f"正在清理旧虚拟环境 {venv_dir} ...")
            shutil.rmtree(venv_dir)
        venv_created_here = not venv_py.is_file()
        if venv_created_here:
            print(f"正在创建虚拟环境 {venv_dir} ...")
            subprocess.run([sys.executable, "-m", "venv", venv_dir.as_posix()], check=True)
            os.environ["_MYRECORD_DEPLOY_VENV_CREATED"] = "1"
        print(f"依赖将装进 {venv_dir}（不污染默认 Python）；改用 {venv_py} 重新执行 deploy ...")
        reexec = [venv_py.as_posix(), "-m", f"{pkg}.main", "deploy"]
        if getattr(args, "user", ""):
            reexec += ["--user", str(args.user)]
        return subprocess.run(reexec, check=False).returncode
    if clean_venv:
        print("[!] 当前正运行在 .venv 内部，无法就地清空；请用系统 python3 执行 --clean-venv。", file=sys.stderr)
        return 2
    venv_created = os.environ.get("_MYRECORD_DEPLOY_VENV_CREATED", "") == "1"
    if not venv_py.is_file():
        print(f"正在创建虚拟环境 {venv_dir} ...")
        subprocess.run([sys.executable, "-m", "venv", venv_dir.as_posix()], check=True)
        venv_created = True
    reqs = _package_dir() / "requirements.txt"
    print("正在把服务端依赖安装到虚拟环境（venv 的 pip）...")
    subprocess.run(
        [venv_py.as_posix(), "-m", "pip", "install", "-r", reqs.as_posix()], check=True
    )
    config_missing = not config.config_path().is_file()
    if config_missing:
        print("[!] 未找到服务端 config.yaml：服务将以默认配置运行（无 AI 能力）。")
        print("    请复制 config.example.yaml 为 config.yaml，并填入 model.api_key。")
    cfg = config.load()
    data_dir = Path(cfg["server"]["data_dir"])
    data_dir.mkdir(parents=True, exist_ok=True)
    if service_user != "root":
        _chown_tree(venv_dir, service_user)
        _chown_tree(data_dir, service_user)
    service_dir = _package_dir()
    project_root = service_dir.parent
    server_dest = _SYSTEMD_UNIT_PATH
    server_dest.parent.mkdir(parents=True, exist_ok=True)
    redeployed = server_dest.exists()
    if redeployed:
        print("检测到已部署的同名服务：先关停旧服务，再覆盖新单元并重新启动。")
        subprocess.run(["systemctl", "stop", "myrecord-server"], check=False)
    server_dest.write_text(
        _render_systemd(str(venv_py), project_root, user=service_user),
        encoding="utf-8",
    )
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "start", "myrecord-server"], check=True)
    api_status = _api_config_status(cfg.get("raw"))
    print("\n================ 部署完成 ================")
    print(f"· 虚拟环境 ：{'已新建' if venv_created else '沿用已有'} {venv_dir}")
    print(f"  （服务端用 {venv_py} 运行，已切到虚拟环境）")
    print(f"· 服务目录 ：{service_dir.as_posix()}")
    print("  （客户端 client/config.yaml 的 ssh.remote_dir 请填写此路径）")
    print(f"· 运行用户 ：{service_user}（请使用同一用户通过 SSH 连接同步）")
    print(f"· API 配置 ：{api_status}")
    print(
        f"· 服务部署 ：已{'覆盖并重新启动' if redeployed else '写入并启动'} "
        "myrecord-server（全机仅此 1 个后台服务，无端口监听，不启用开机自启动）"
    )
    print("· 数据备份 ：每周自动备份已内置（Python 标准库 tarfile，默认备份到 backups/，")
    print(f"  保留最近 7 份；手动备份可执行 {venv_py.as_posix()} -m {pkg}.main backup）")
    if config_missing:
        print("· 配置提醒 ：未找到 config.yaml，服务以默认配置（无 AI）运行；")
        print("  复制 config.example.yaml 为 config.yaml 并填入 model.api_key 后 restart 即可。")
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
    dep.add_argument(
        "--clean-venv",
        action="store_true",
        help="源码部署时先清空旧 .venv 再重建（单文件 zipapp 模式无需虚拟环境）",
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

"""客户端入口：交互记录界面（python -m client 或 MyRecord.pyz）。"""

from .cli import run_interactive


def main() -> int:
    return run_interactive()


def entrypoint() -> None:
    """zipapp（`-m client.__main__:entrypoint`）入口：把返回码透传为进程退出码。"""
    raise SystemExit(main())


if __name__ == "__main__":
    entrypoint()

"""服务端包入口：支持 `python -m server` 与单文件 zipapp（MyRecord-server.pyz）。"""

from .main import main


def entrypoint() -> None:
    """zipapp（`-m server.__main__:entrypoint`）入口：把非零返回码透传为进程退出码。"""
    raise SystemExit(main())


if __name__ == "__main__":
    entrypoint()

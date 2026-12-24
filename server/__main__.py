"""服务端包入口：支持 `python -m server` 与单文件 zipapp（MyRecord-server.pyz）。"""

from .main import main


if __name__ == "__main__":
    raise SystemExit(main())

"""
uvicorn 起動エントリポイントモジュール。

[アーキテクチャ要約]
`.env` / 環境変数から設定をロードし、FastAPI + MCP 統合 ASGI サーバーを起動する。
"""

from __future__ import annotations

import logging

import uvicorn

from .app import create_app
from .config import load_settings


def main() -> None:
    """muse-bridge サーバーを起動する。"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    settings = load_settings()
    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.bind_host,
        port=settings.bind_port,
        log_level="info",
        access_log=True,
    )


if __name__ == "__main__":
    main()

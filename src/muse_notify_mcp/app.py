"""
FastAPI + MCP (Streamable HTTP) 統合アプリケーションモジュール。

[アーキテクチャ要約]
単一の ASGI プロセス上で以下の両インターフェースを提供する:
- MCP Streamable HTTP: `POST/GET/DELETE /mcp`
- REST API: `POST /v1/hooks/custom`, `GET /v1/deliveries/{receipt_id}`, `GET /healthz`

[設計意図 (Why)]
- Streamable HTTP のストリーミング応答と衝突しないよう、認証は `BaseHTTPMiddleware` ではなく
  純粋 ASGI ミドルウェア（`BearerAuthMiddleware`）で実装する。
- `/mcp` への末尾スラッシュなし POST で 307 リダイレクトが起きないよう、
  FastMCP (`streamable_http_path="/mcp"`) の ASGI アプリをルート定義後の `/` にマウントする。
"""

from __future__ import annotations

import json
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from . import __version__
from .config import Settings, load_settings, mask_session_id
from .db import DeliveryRepository
from .mcp_server import create_mcp_server
from .security import (
    MAX_PAYLOAD_BYTES,
    build_dedup_key,
    build_envelope_message,
    verify_bearer_token,
)
from .sender import MuseSender, SubprocessMuseSender
from .worker import DeliveryWorker


class BearerAuthMiddleware:
    """`/healthz` を除く全 HTTP リクエストへ Bearer 認証を強制する純粋 ASGI ミドルウェア。"""

    def __init__(self, app: Any, expected_token: str) -> None:
        self.app = app
        self.expected_token = expected_token

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("path") == "/healthz":
            await self.app(scope, receive, send)
            return

        auth_header: str | None = None
        for key, value in scope.get("headers", []):
            if key.lower() == b"authorization":
                auth_header = value.decode("latin-1")
                break

        if not verify_bearer_token(auth_header, self.expected_token):
            resp = JSONResponse(
                status_code=401,
                content={"detail": "Unauthorized"},
                headers={"WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    """Content-Length と実ストリームの両面から 32 KiB 上限を強制してボディを読み込む。"""
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                raise ValueError("PAYLOAD_TOO_LARGE")
        except ValueError as exc:
            if str(exc) == "PAYLOAD_TOO_LARGE":
                raise

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("PAYLOAD_TOO_LARGE")
        chunks.append(chunk)
    return b"".join(chunks)


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned if cleaned else None
    raise ValueError("Metadata fields must be strings")


def create_app(
    settings: Settings | None = None,
    sender: MuseSender | None = None,
) -> FastAPI:
    """FastAPI アプリケーションとバックグラウンドワーカー・MCP を組み立てて返す。"""
    cfg = settings or load_settings()
    repo = DeliveryRepository(cfg.db_path, retention_days=cfg.retention_days)
    active_sender: MuseSender = sender or SubprocessMuseSender(
        binary_path=cfg.musegadget_bin,
        socket_path=cfg.musegadget_sock,
    )
    worker = DeliveryWorker(repo=repo, sender=active_sender, settings=cfg)
    mcp = create_mcp_server(cfg, repo, worker)
    mcp_asgi_app = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        repo.init_db()
        await worker.start()
        async with mcp.session_manager.run():
            yield
        await worker.stop()

    app = FastAPI(
        title="muse-notify-mcp",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(BearerAuthMiddleware, expected_token=cfg.hook_token)

    # テストや外部から状態参照できるよう state へ保持
    app.state.settings = cfg
    app.state.repo = repo
    app.state.worker = worker

    @app.get("/healthz")
    async def healthz() -> Response:
        socket_ok = active_sender.is_socket_available()
        status_code = 200 if socket_ok else 503
        return JSONResponse(
            status_code=status_code,
            content={
                "status": "ok" if socket_ok else "degraded",
                "socket_available": socket_ok,
                "version": __version__,
            },
        )

    @app.post("/v1/hooks/custom")
    async def post_custom_hook(request: Request) -> Response:
        try:
            raw_body = await _read_bounded_body(request, MAX_PAYLOAD_BYTES)
        except ValueError:
            return JSONResponse(
                status_code=413,
                content={"detail": f"Payload exceeds {MAX_PAYLOAD_BYTES} bytes limit"},
            )

        if not raw_body or not raw_body.strip():
            return JSONResponse(status_code=400, content={"detail": "Empty request body"})

        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        body_meta: dict[str, Any] = {}
        payload: Any

        try:
            text_body = raw_body.decode("utf-8")
        except UnicodeDecodeError:
            return JSONResponse(status_code=400, content={"detail": "Request body must be valid UTF-8"})

        if content_type == "application/json":
            try:
                parsed = json.loads(text_body)
            except json.JSONDecodeError:
                return JSONResponse(status_code=400, content={"detail": "Invalid JSON body"})
            if isinstance(parsed, dict):
                body_meta = parsed
                payload = parsed["message"] if "message" in parsed else parsed
                normalized_body = json.dumps(parsed, ensure_ascii=False, sort_keys=True)
            else:
                payload = parsed
                normalized_body = json.dumps(parsed, ensure_ascii=False)
        else:
            payload = text_body
            normalized_body = text_body

        # ヘッダー最優先、未指定時は JSON ボディトップレベルを補完値として採用
        try:
            target = _optional_str(request.headers.get("x-target")) or _optional_str(body_meta.get("target"))
            session_id_arg = _optional_str(request.headers.get("x-session-id")) or _optional_str(
                body_meta.get("session_id")
            )
            event_type = _optional_str(request.headers.get("x-event-type")) or _optional_str(
                body_meta.get("event_type")
            )
            source = (
                _optional_str(request.headers.get("x-source"))
                or _optional_str(body_meta.get("source"))
                or "webhook"
            )
            idempotency_key = _optional_str(request.headers.get("idempotency-key")) or _optional_str(
                body_meta.get("idempotency_key")
            )
            resolved_session_id, resolved_target = cfg.resolve_destination(
                target=target,
                session_id=session_id_arg,
                event_type=event_type,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})

        dedup_key = build_dedup_key(
            session_id=resolved_session_id,
            normalized_body=normalized_body,
            idempotency_key=idempotency_key,
        )
        now = int(time.time())
        receipt_id = str(uuid.uuid4())
        envelope_text = build_envelope_message(
            receipt_id=receipt_id,
            source=source,
            event_type=event_type,
            received_at=now,
            payload=payload,
        )

        row, is_dup = repo.enqueue_or_get_duplicate(
            receipt_id=receipt_id,
            dedup_key=dedup_key,
            source=source,
            event_type=event_type,
            session_id=resolved_session_id,
            payload_json=envelope_text,
            now=now,
        )
        if not is_dup:
            worker.notify_new_item()

        return JSONResponse(
            status_code=200 if is_dup else 202,
            content={
                "receipt_id": row["id"],
                "status": row["status"],
                "duplicate": is_dup,
                "resolved_target": resolved_target,
            },
        )

    @app.get("/v1/deliveries/{receipt_id}")
    async def get_delivery(receipt_id: str) -> Response:
        row = repo.get_by_id(receipt_id)
        if row is None:
            return JSONResponse(status_code=404, content={"detail": "Delivery not found"})
        return JSONResponse(
            status_code=200,
            content={
                "receipt_id": row["id"],
                "status": row["status"],
                "source": row["source"],
                "event_type": row["event_type"],
                "session_id_masked": mask_session_id(row["session_id"]),
                "error_summary": row["error_summary"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            },
        )

    # 【Why】FastAPI ルート群の後段に "/" へマウントすることで、POST /mcp（末尾スラッシュなし）を
    # 307 リダイレクトなしで FastMCP 側の Route("/mcp") へ直接通す。
    app.mount("/", mcp_asgi_app)
    return app

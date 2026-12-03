"""
MCP (Streamable HTTP) サーバー定義モジュール。

[アーキテクチャ要約]
AI エージェント（Claude Code / agy / Gemini CLI / Hermes Agent 等）向けに
`notify_muse` / `get_delivery_status` / `list_targets` の 3 ツールを提供する
ステートレス Streamable HTTP MCP サーバーを構築する。
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from .config import Settings, mask_session_id
from .db import DeliveryRepository
from .security import MAX_PAYLOAD_BYTES, build_dedup_key, build_envelope_message
from .worker import DeliveryWorker


def create_mcp_server(
    settings: Settings,
    repo: DeliveryRepository,
    worker: DeliveryWorker,
) -> FastMCP:
    """Muse 通知用ツール群を登録した FastMCP インスタンスを生成する。"""
    # 【Why】LAN 内 IP や Docker (host.docker.internal) 経由の Host ヘッダーを
    # ブロックしないよう DNS Rebinding Protection を無効化し、Bearer 認証で保護する。
    mcp = FastMCP(
        "muse-notify-mcp",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool(
        name="notify_muse",
        description=(
            "Muse のサイドチャットへ非同期で通知メッセージを送信します（投げる専用）。"
            "送信受付後、即座に receipt_id と状態（queued）を返します。"
        ),
    )
    def notify_muse(
        message: str,
        target: str | None = None,
        session_id: str | None = None,
        source: str = "mcp",
        event_type: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Muse へ通知をキュー登録する。"""
        if not message or not message.strip():
            raise ValueError("message must not be empty")
        raw_bytes = message.encode("utf-8")
        if len(raw_bytes) > MAX_PAYLOAD_BYTES:
            raise ValueError(f"message exceeds {MAX_PAYLOAD_BYTES} bytes limit")

        resolved_session_id, resolved_target = settings.resolve_destination(
            target=target,
            session_id=session_id,
            event_type=event_type,
        )
        dedup_key = build_dedup_key(
            session_id=resolved_session_id,
            normalized_body=message,
            idempotency_key=idempotency_key,
        )

        now = int(time.time())
        receipt_id = str(uuid.uuid4())
        source_name = (source or "mcp").strip() or "mcp"
        envelope_text = build_envelope_message(
            receipt_id=receipt_id,
            source=source_name,
            event_type=event_type,
            received_at=now,
            payload=message,
        )
        row, is_dup = repo.enqueue_or_get_duplicate(
            receipt_id=receipt_id,
            dedup_key=dedup_key,
            source=source_name,
            event_type=event_type,
            session_id=resolved_session_id,
            payload_json=envelope_text,
            now=now,
        )
        if not is_dup:
            worker.notify_new_item()

        return {
            "receipt_id": row["id"],
            "status": row["status"],
            "duplicate": is_dup,
            "resolved_target": resolved_target,
        }

    @mcp.tool(
        name="get_delivery_status",
        description="notify_muse で発行された receipt_id の配送状況を取得します。",
    )
    def get_delivery_status(receipt_id: str) -> dict[str, Any]:
        """指定された receipt_id の配送状態メタデータを返す。"""
        row = repo.get_by_id(receipt_id.strip())
        if row is None:
            raise ValueError(f"Delivery not found: {receipt_id}")
        return {
            "receipt_id": row["id"],
            "status": row["status"],
            "source": row["source"],
            "event_type": row["event_type"],
            "session_id_masked": mask_session_id(row["session_id"]),
            "error_summary": row["error_summary"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @mcp.tool(
        name="list_targets",
        description="設定済みの宛先エイリアス名一覧（session_id はマスク表示）を返します。",
    )
    def list_targets() -> dict[str, Any]:
        """登録済みターゲットエイリアス一覧を返す。"""
        targets = [
            {"name": name, "session_id_masked": mask_session_id(sid)}
            for name, sid in sorted(settings.route_map.items())
        ]
        return {
            "default_configured": bool(settings.default_session_id),
            "targets": targets,
        }

    return mcp

"""REST API および MCP Streamable HTTP (/mcp) エンドポイント統合テスト。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from muse_notify_mcp.app import create_app
from muse_notify_mcp.config import Settings
from muse_notify_mcp.sender import SendResult


class StubSender:
    """API 統合テスト用のスタブ配送実装。"""

    def __init__(self, socket_ok: bool = True) -> None:
        self.socket_ok = socket_ok
        self.sent_messages: list[tuple[str, str]] = []

    def is_socket_available(self) -> bool:
        return self.socket_ok

    async def send(self, session_id: str, message: str, timeout_sec: float) -> SendResult:
        self.sent_messages.append((session_id, message))
        return SendResult(status="sent")


def _build_test_settings(tmp_path: Path) -> Settings:
    return Settings(
        hook_token="test-hook-token-abcdef",
        default_session_id="sess_default_12345678",
        route_map={
            "default": "sess_default_12345678",
            "alerts": "sess_alerts_99887766",
        },
        min_interval_sec=0.01,
        send_timeout_sec=5.0,
        max_hourly_sends=30,
        retention_days=7,
        db_path=tmp_path / "data" / "api_test.db",
    )


def test_healthz_and_auth_enforcement(tmp_path: Path) -> None:
    cfg = _build_test_settings(tmp_path)
    sender = StubSender(socket_ok=True)
    app = create_app(cfg, sender=sender)

    with TestClient(app) as client:
        # /healthz は認証不要
        res = client.get("/healthz")
        assert res.status_code == 200
        assert res.json()["socket_available"] is True

        # ソケット不可時は 503
        sender.socket_ok = False
        res_down = client.get("/healthz")
        assert res_down.status_code == 503
        assert res_down.json()["status"] == "degraded"

        # 認証なしは /v1/* も /mcp も 401
        assert client.post("/v1/hooks/custom", json={"message": "hi"}).status_code == 401
        assert client.get("/v1/deliveries/none").status_code == 401
        assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401


def test_rest_hooks_dedup_priority_and_limits(tmp_path: Path) -> None:
    cfg = _build_test_settings(tmp_path)
    sender = StubSender(socket_ok=True)
    app = create_app(cfg, sender=sender)
    headers = {"Authorization": f"Bearer {cfg.hook_token}"}

    with TestClient(app) as client:
        # 1. JSON 新規受付 -> 202、重複 -> 200
        r1 = client.post(
            "/v1/hooks/custom",
            headers={**headers, "X-Target": "alerts", "X-Source": "n8n", "X-Event-Type": "disk"},
            json={"message": "Disk 90%", "target": "default"},
        )
        assert r1.status_code == 202
        d1 = r1.json()
        assert d1["duplicate"] is False
        assert d1["resolved_target"] == "alerts"  # ヘッダーが JSON ボディより優先

        r2 = client.post(
            "/v1/hooks/custom",
            headers={**headers, "X-Target": "alerts", "X-Source": "n8n", "X-Event-Type": "disk"},
            json={"message": "Disk 90%", "target": "default"},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["duplicate"] is True
        assert d2["receipt_id"] == d1["receipt_id"]

        # 2. text/plain 受付
        r_plain = client.post(
            "/v1/hooks/custom",
            headers={**headers, "Content-Type": "text/plain; charset=utf-8", "Idempotency-Key": "plain-1"},
            content="Plain alert text",
        )
        assert r_plain.status_code == 202

        # 3. 未知 target は 400
        r_bad_target = client.post(
            "/v1/hooks/custom",
            headers={**headers, "X-Target": "missing_room"},
            json={"message": "test"},
        )
        assert r_bad_target.status_code == 400

        # 4. 32 KiB 超過は 413
        r_too_big = client.post(
            "/v1/hooks/custom",
            headers={**headers, "Content-Type": "text/plain"},
            content="x" * (32 * 1024 + 1),
        )
        assert r_too_big.status_code == 413

        # 5. 配送ステータス照会（存在 & 非存在 404）
        import time

        time.sleep(0.15)
        st = client.get(f"/v1/deliveries/{d1['receipt_id']}", headers=headers)
        assert st.status_code == 200
        st_json = st.json()
        assert st_json["status"] == "sent"
        assert st_json["session_id_masked"] == "sess...7766"
        assert client.get("/v1/deliveries/does-not-exist", headers=headers).status_code == 404


def test_mcp_streamable_http_tools(tmp_path: Path) -> None:
    cfg = _build_test_settings(tmp_path)
    sender = StubSender(socket_ok=True)
    app = create_app(cfg, sender=sender)
    mcp_headers = {
        "Authorization": f"Bearer {cfg.hook_token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }

    with TestClient(app) as client:
        # 1. initialize (リダイレクトなしで 200 を返すこと)
        init_res = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
            follow_redirects=False,
        )
        assert init_res.status_code == 200
        assert init_res.json()["result"]["serverInfo"]["name"] == "muse-notify-mcp"

        # 2. tools/list
        list_res = client.post(
            "/mcp",
            headers=mcp_headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            follow_redirects=False,
        )
        assert list_res.status_code == 200
        tool_names = {t["name"] for t in list_res.json()["result"]["tools"]}
        assert tool_names == {"notify_muse", "get_delivery_status", "list_targets"}

        # 3. tools/call -> list_targets
        targets_res = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_targets", "arguments": {}},
            },
            follow_redirects=False,
        )
        assert targets_res.status_code == 200
        targets_payload = targets_res.json()["result"]["structuredContent"]
        assert targets_payload["default_configured"] is True
        assert {t["name"] for t in targets_payload["targets"]} == {"alerts", "default"}

        # 4. tools/call -> notify_muse & get_delivery_status
        notify_res = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "notify_muse",
                    "arguments": {
                        "message": "MCP経由テスト通知",
                        "target": "alerts",
                        "source": "claude-code",
                    },
                },
            },
            follow_redirects=False,
        )
        assert notify_res.status_code == 200
        notify_out = notify_res.json()["result"]["structuredContent"]
        assert notify_out["status"] == "queued"
        assert notify_out["duplicate"] is False
        assert notify_out["resolved_target"] == "alerts"

        import time

        time.sleep(0.1)
        status_res = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "get_delivery_status",
                    "arguments": {"receipt_id": notify_out["receipt_id"]},
                },
            },
            follow_redirects=False,
        )
        assert status_res.status_code == 200
        status_out = status_res.json()["result"]["structuredContent"]
        assert status_out["status"] == "sent"
        assert len(sender.sent_messages) == 1
        assert sender.sent_messages[0][0] == "sess_alerts_99887766"

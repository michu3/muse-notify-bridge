"""SQLite リポジトリ（WAL・重複・リカバリ・掃除）と配送ワーカーの統合テスト。"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

import pytest

from muse_notify_mcp.config import Settings
from muse_notify_mcp.db import DeliveryRepository
from muse_notify_mcp.sender import SendResult
from muse_notify_mcp.worker import DeliveryWorker


class FakeSender:
    """テスト用のインメモリ配送モック。"""

    def __init__(self, outcome: str = "sent", delay_sec: float = 0.0) -> None:
        self.outcome = outcome
        self.delay_sec = delay_sec
        self.calls: list[tuple[str, str, float]] = []
        self.call_times: list[float] = []
        self.socket_ok = True

    def is_socket_available(self) -> bool:
        return self.socket_ok

    async def send(self, session_id: str, message: str, timeout_sec: float) -> SendResult:
        self.calls.append((session_id, message, timeout_sec))
        self.call_times.append(time.monotonic())
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        if self.outcome == "sent":
            return SendResult(status="sent")
        if self.outcome == "unknown":
            return SendResult(status="unknown", error_summary="simulated timeout")
        return SendResult(status="failed", error_summary="simulated error")


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = dict(
        hook_token="tok",
        default_session_id="sess_default_12345678",
        route_map={"default": "sess_default_12345678"},
        min_interval_sec=0.05,
        send_timeout_sec=1.0,
        max_hourly_sends=30,
        retention_days=7,
        db_path=tmp_path / "data" / "muse_bridge.db",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_sqlite_wal_dedup_expiration_and_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "muse_bridge.db"
    repo = DeliveryRepository(db_path, retention_days=7)
    repo.init_db()

    # WAL モード検証
    conn = sqlite3.connect(str(db_path))
    mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    conn.close()
    assert mode.lower() == "wal"

    now = 1_700_000_000
    row1, dup1 = repo.enqueue_or_get_duplicate(
        receipt_id="r1",
        dedup_key="sha256:abc",
        source="pytest",
        event_type="info",
        session_id="sess_1",
        payload_json="body1",
        now=now,
    )
    assert dup1 is False
    assert row1["status"] == "queued"

    # 保持期間内の重複は既存を返す
    row2, dup2 = repo.enqueue_or_get_duplicate(
        receipt_id="r2",
        dedup_key="sha256:abc",
        source="pytest",
        event_type="info",
        session_id="sess_1",
        payload_json="body1",
        now=now + 100,
    )
    assert dup2 is True
    assert row2["id"] == "r1"

    # sending 状態へ遷移させたあと、再起動リカバリで unknown かつ payload_json=NULL になること
    claimed = repo.claim_next_queued(now=now + 110)
    assert claimed is not None and claimed["id"] == "r1"
    recovered = repo.recover_stale_sending(now=now + 200)
    assert recovered == 1
    after_rec = repo.get_by_id("r1")
    assert after_rec is not None
    assert after_rec["status"] == "unknown"
    assert after_rec["payload_json"] is None

    # 7日以上経過後の同一 dedup_key は新規登録が許可されること
    row3, dup3 = repo.enqueue_or_get_duplicate(
        receipt_id="r3",
        dedup_key="sha256:abc",
        source="pytest",
        event_type="info",
        session_id="sess_1",
        payload_json="body1-again",
        now=now + (8 * 86400),
    )
    assert dup3 is False
    assert row3["id"] == "r3"

    # cleanup_expired は期限切れ終端レコードのみ消去し、新規 queued (r3) は残す
    deleted = repo.cleanup_expired(before_epoch=now + (7 * 86400))
    assert deleted == 0  # r1 は既に上書き削除済み
    assert repo.get_by_id("r3") is not None


async def test_worker_serial_rate_limit_and_payload_clear(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path, min_interval_sec=0.12)
    repo = DeliveryRepository(cfg.db_path, retention_days=cfg.retention_days)
    repo.init_db()
    sender = FakeSender(outcome="sent")
    worker = DeliveryWorker(repo=repo, sender=sender, settings=cfg)

    now = int(time.time())
    repo.enqueue_or_get_duplicate(
        receipt_id="w1",
        dedup_key="k1",
        source="pytest",
        event_type=None,
        session_id="sess_a",
        payload_json="msg-1",
        now=now,
    )
    repo.enqueue_or_get_duplicate(
        receipt_id="w2",
        dedup_key="k2",
        source="pytest",
        event_type=None,
        session_id="sess_a",
        payload_json="msg-2",
        now=now + 1,
    )

    await worker.start()
    try:
        for _ in range(40):
            r1 = repo.get_by_id("w1")
            r2 = repo.get_by_id("w2")
            if r1 and r2 and r1["status"] == "sent" and r2["status"] == "sent":
                break
            await asyncio.sleep(0.03)
    finally:
        await worker.stop()

    assert len(sender.calls) == 2
    assert sender.calls[0][1] == "msg-1"
    assert sender.calls[1][1] == "msg-2"
    # 最小送信間隔が守られていること
    assert sender.call_times[1] - sender.call_times[0] >= 0.10
    # 完了後に本文が消去されていること
    r1 = repo.get_by_id("w1")
    r2 = repo.get_by_id("w2")
    assert r1 is not None and r1["payload_json"] is None
    assert r2 is not None and r2["payload_json"] is None


async def test_worker_circuit_breaker_and_timeout_unknown(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path, min_interval_sec=0.01, max_hourly_sends=2)
    repo = DeliveryRepository(cfg.db_path, retention_days=cfg.retention_days)
    repo.init_db()
    sender = FakeSender(outcome="unknown")
    worker = DeliveryWorker(repo=repo, sender=sender, settings=cfg)

    now = int(time.time())
    for i in range(1, 4):
        repo.enqueue_or_get_duplicate(
            receipt_id=f"cb-{i}",
            dedup_key=f"cb-k-{i}",
            source="pytest",
            event_type=None,
            session_id="sess_a",
            payload_json=f"msg-{i}",
            now=now + i,
        )

    await worker.start()
    try:
        for _ in range(50):
            r3 = repo.get_by_id("cb-3")
            if r3 and r3["status"] == "suppressed":
                break
            await asyncio.sleep(0.02)
    finally:
        await worker.stop()

    r1 = repo.get_by_id("cb-1")
    r2 = repo.get_by_id("cb-2")
    r3 = repo.get_by_id("cb-3")
    assert r1 is not None and r1["status"] == "unknown" and r1["payload_json"] is None
    assert r2 is not None and r2["status"] == "unknown" and r2["payload_json"] is None
    assert r3 is not None and r3["status"] == "suppressed" and r3["payload_json"] is None
    # 3件目はサーキットブレーカーにより送信が呼ばれないこと
    assert len(sender.calls) == 2

"""
非同期・直列配送ワーカーモジュール。

[アーキテクチャ要約]
SQLite キューから `queued` レコードを FIFO で 1 件ずつ取り出し、
流量制限（最小送信間隔）・サーキットブレーカー（時間あたり上限）・定期クリーンアップを
適用しながら `MuseSender` へ引き渡すバックグラウンドワーカー。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from .config import Settings
from .db import DeliveryRepository
from .sender import MuseSender

logger = logging.getLogger(__name__)


class DeliveryWorker:
    """SQLite キューを単一タスクで直列処理するワーカー。"""

    def __init__(
        self,
        repo: DeliveryRepository,
        sender: MuseSender,
        settings: Settings,
    ) -> None:
        self.repo = repo
        self.sender = sender
        self.settings = settings
        self._wakeup_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._last_send_monotonic: float | None = None
        self._last_cleanup_monotonic: float = 0.0

    def notify_new_item(self) -> None:
        """新規キュー登録時に待機中のワーカーループを即時起床させる。"""
        self._wakeup_event.set()

    async def start(self) -> None:
        """起動時クラッシュリカバリを実行し、バックグラウンドワーカーを開始する。"""
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        recovered = self.repo.recover_stale_sending()
        if recovered:
            logger.warning("Recovered %d stale sending deliveries to unknown", recovered)
        self._task = asyncio.create_task(self._run_loop(), name="muse-delivery-worker")

    async def stop(self) -> None:
        """ワーカーを安全に停止する。"""
        self._stop_event.set()
        self._wakeup_event.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _sleep_interruptible(self, seconds: float) -> None:
        """停止要求で即座に中断可能な待機。"""
        if seconds <= 0:
            return
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except TimeoutError:
            pass

    def _maybe_cleanup_expired(self, now_epoch: int, now_mono: float) -> None:
        """1 時間ごとに保持期限切れレコードを自動削除する。"""
        if now_mono - self._last_cleanup_monotonic < 3600.0:
            return
        before_epoch = now_epoch - max(1, self.settings.retention_days) * 86400
        deleted = self.repo.cleanup_expired(before_epoch)
        self._last_cleanup_monotonic = now_mono
        if deleted:
            logger.info("Cleaned up %d expired delivery records", deleted)

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                now_epoch = int(time.time())
                now_mono = time.monotonic()
                self._maybe_cleanup_expired(now_epoch, now_mono)

                item = self.repo.claim_next_queued(now=now_epoch)
                if item is None:
                    self._wakeup_event.clear()
                    # clear 直前に新規登録が入った場合に備え、再確認してから待機する
                    if self.repo.claim_next_queued(now=int(time.time())) is None:
                        try:
                            await asyncio.wait_for(self._wakeup_event.wait(), timeout=30.0)
                        except TimeoutError:
                            pass
                        continue
                    # まれに clear と並行して取り出せた場合はその場で処理へ進む
                else:
                    await self._process_claimed_item(item)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in DeliveryWorker loop")
                await self._sleep_interruptible(2.0)

    async def _process_claimed_item(self, item: dict) -> None:
        """取り出した 1 件に対し流量制限・サーキットブレーカー・送信を実行する。"""
        receipt_id = item["id"]
        now_epoch = int(time.time())

        # 1. サーキットブレーカー確認（時間あたり上限超過時は待たずに抑止）
        recent_count = self.repo.count_recent_attempts(now_epoch - 3600)
        if recent_count >= self.settings.max_hourly_sends:
            self.repo.mark_terminal(
                receipt_id,
                "suppressed",
                now=now_epoch,
                error_summary=f"Hourly send limit ({self.settings.max_hourly_sends}) exceeded",
            )
            logger.warning("Suppressed delivery %s due to hourly limit", receipt_id)
            return

        # 2. 直列配送の最小送信間隔を遵守
        if self._last_send_monotonic is not None:
            elapsed = time.monotonic() - self._last_send_monotonic
            wait_sec = self.settings.min_interval_sec - elapsed
            if wait_sec > 0:
                await self._sleep_interruptible(wait_sec)
                if self._stop_event.is_set():
                    # 送信前に停止されたため unknown へ倒して終了（再起動リカバリと同じ扱い）
                    self.repo.mark_terminal(
                        receipt_id,
                        "unknown",
                        now=int(time.time()),
                        error_summary="Worker stopped before send",
                    )
                    return

        # 3. 送信実行（完了後に最新時刻を記録し本文を必ず消去）
        payload_text = item.get("payload_json") or ""
        result = await self.sender.send(
            session_id=item["session_id"],
            message=payload_text,
            timeout_sec=self.settings.send_timeout_sec,
        )
        self._last_send_monotonic = time.monotonic()
        self.repo.mark_terminal(
            receipt_id,
            result.status,
            now=int(time.time()),
            error_summary=result.error_summary,
        )

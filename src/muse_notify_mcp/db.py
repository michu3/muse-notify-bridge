"""
SQLite 永続化・重複排除・配送キューリポジトリモジュール。

[アーキテクチャ要約]
FastAPI/MCP からの受信登録と、バックグラウンド配送ワーカーからの状態更新を
WAL モード有効の単一 SQLite データベース（deliveries テーブル）上で安全に調停する。

[設計意図 (Why)]
- 受信直後に `queued` 状態で永続化することで、即時の 202 応答と再起動時の耐障害性を両立。
- 終端状態遷移時に `payload_json` を NULL 化し、機密を含む通知本文をディスクに残さない。
- 7 日経過後の重複キー再登録を許可するため、期限切れレコードがあれば挿入前に削除する。
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

TERMINAL_STATUSES = frozenset({"sent", "failed", "unknown", "suppressed"})


def _truncate_error(msg: str | None, limit: int = 500) -> str | None:
    """error_summary を診断用の上限文字数へ丸める。"""
    if msg is None:
        return None
    cleaned = " ".join(msg.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."


class DeliveryRepository:
    """deliveries テーブルを操作するスレッドセーフな SQLite リポジトリ。"""

    def __init__(self, db_path: Path, retention_days: int = 7) -> None:
        self.db_path = Path(db_path)
        self.retention_sec = max(1, retention_days) * 86400
        # 【Why】FastAPI の async タスクやスレッド間で sqlite3 コネクション操作が競合しないよう明示ロックで直列化する。
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def init_db(self) -> None:
        """DB ディレクトリ・ファイル・テーブル・インデックスを初期化する。"""
        parent = self.db_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass

        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS deliveries (
                        id TEXT PRIMARY KEY,
                        dedup_key TEXT UNIQUE NOT NULL,
                        source TEXT NOT NULL,
                        event_type TEXT,
                        session_id TEXT NOT NULL,
                        payload_json TEXT,
                        status TEXT NOT NULL,
                        error_summary TEXT,
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_deliveries_status_created
                    ON deliveries (status, created_at);
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_deliveries_created_at
                    ON deliveries (created_at);
                    """
                )
            finally:
                conn.close()

        try:
            if self.db_path.exists():
                os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def enqueue_or_get_duplicate(
        self,
        *,
        receipt_id: str,
        dedup_key: str,
        source: str,
        event_type: str | None,
        session_id: str,
        payload_json: str,
        now: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """
        重複キーを確認し、有効期限内の既存レコードがあれば (既存レコード, True) を返す。
        存在しない（または保持期限切れの）場合は新規 `queued` レコードを登録し (新規レコード, False) を返す。
        """
        ts = int(time.time()) if now is None else now
        expire_before = ts - self.retention_sec

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing = conn.execute(
                    "SELECT * FROM deliveries WHERE dedup_key = ?",
                    (dedup_key,),
                ).fetchone()

                if existing is not None:
                    # 保持期限切れの終端レコードが掃除前に残っていた場合は破棄して再送を受け付ける
                    if existing["created_at"] < expire_before and existing["status"] in TERMINAL_STATUSES:
                        conn.execute("DELETE FROM deliveries WHERE id = ?", (existing["id"],))
                    else:
                        conn.execute("COMMIT;")
                        return dict(existing), True

                conn.execute(
                    """
                    INSERT INTO deliveries (
                        id, dedup_key, source, event_type, session_id,
                        payload_json, status, error_summary, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'queued', NULL, ?, ?)
                    """,
                    (receipt_id, dedup_key, source, event_type, session_id, payload_json, ts, ts),
                )
                created = conn.execute(
                    "SELECT * FROM deliveries WHERE id = ?",
                    (receipt_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return dict(created), False
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def get_by_id(self, receipt_id: str) -> dict[str, Any] | None:
        """receipt_id に対応するレコードを取得する。"""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM deliveries WHERE id = ?",
                    (receipt_id,),
                ).fetchone()
                return self._row_to_dict(row)
            finally:
                conn.close()

    def recover_stale_sending(self, now: int | None = None) -> int:
        """
        プロセス再起動・クラッシュ後に残存している `sending` レコードを `unknown` へ遷移させる。

        【Why】再起動前の send-user-msg が Muse へ届いた後に落ちた可能性があるため、
        自動再送による二重送信を避ける目的で必ず unknown とし本文を消去する。
        """
        ts = int(time.time()) if now is None else now
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cur = conn.execute(
                    """
                    UPDATE deliveries
                    SET status = 'unknown',
                        payload_json = NULL,
                        error_summary = 'Interrupted while sending (process restart recovery)',
                        updated_at = ?
                    WHERE status = 'sending'
                    """,
                    (ts,),
                )
                conn.execute("COMMIT;")
                return cur.rowcount
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def claim_next_queued(self, now: int | None = None) -> dict[str, Any] | None:
        """最古の `queued` レコードを 1 件原子的（sending 遷移付き）で取り出す。"""
        ts = int(time.time()) if now is None else now
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    """
                    SELECT * FROM deliveries
                    WHERE status = 'queued'
                    ORDER BY created_at ASC, rowid ASC
                    LIMIT 1
                    """
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return None

                conn.execute(
                    "UPDATE deliveries SET status = 'sending', updated_at = ? WHERE id = ?",
                    (ts, row["id"]),
                )
                claimed = conn.execute(
                    "SELECT * FROM deliveries WHERE id = ?",
                    (row["id"],),
                ).fetchone()
                conn.execute("COMMIT;")
                return dict(claimed)
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def mark_terminal(
        self,
        receipt_id: str,
        status: str,
        now: int | None = None,
        error_summary: str | None = None,
    ) -> None:
        """配送完了・失敗・タイムアウト・抑止の終端状態を記録し、payload_json を確実に消去する。"""
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"Invalid terminal status: {status}")
        ts = int(time.time()) if now is None else now
        truncated_err = _truncate_error(error_summary)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    UPDATE deliveries
                    SET status = ?,
                        payload_json = NULL,
                        error_summary = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (status, truncated_err, ts, receipt_id),
                )
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def count_recent_attempts(self, since_epoch: int) -> int:
        """サーキットブレーカー判定用: 指定時刻以降の送信試行（sent / unknown）件数を返す。"""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM deliveries
                    WHERE status IN ('sent', 'unknown') AND updated_at >= ?
                    """,
                    (since_epoch,),
                ).fetchone()
                return int(row["cnt"]) if row is not None else 0
            finally:
                conn.close()

    def cleanup_expired(self, before_epoch: int) -> int:
        """保持期限（7日）を過ぎた終端レコードを削除する。"""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cur = conn.execute(
                    """
                    DELETE FROM deliveries
                    WHERE created_at < ? AND status NOT IN ('queued', 'sending')
                    """,
                    (before_epoch,),
                )
                conn.execute("COMMIT;")
                return cur.rowcount
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

"""
musegadget サブプロセス送信ドライバモジュール。

[アーキテクチャ要約]
ホスト上の `/usr/local/bin/musegadget send-user-msg` を非同期サブプロセスとして安全に起動し、
指定した Muse サイドチャット（session_id）へ stdin 経由でエンベロープ本文を配送する。

[設計意図 (Why)]
- 引数長制限や `ps` コマンドでの本文露出を防ぐため、メッセージ本文はコマンドライン引数ではなく stdin (`-`) で渡す。
- タイムアウト時は二重送信を防ぐためリトライせず `unknown` ステータスを返す。
- `musegadget.sock` のグループ権限（例: root:<bridge-group>, 0660）により、`muse-bridge` は非 root ユーザーで稼働できる。
"""

from __future__ import annotations

import asyncio
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

DeliveryOutcome = Literal["sent", "failed", "unknown"]


@dataclass(frozen=True)
class SendResult:
    """1 回の配送試行結果。"""

    status: DeliveryOutcome
    error_summary: str | None = None


class MuseSender(Protocol):
    """配送バックエンドの抽象プロトコル（テスト時はモックへ差し替え可能）。"""

    def is_socket_available(self) -> bool:
        """送信バックエンド（UNIX ソケット等）が疎通可能状態かを返す。"""
        ...

    async def send(self, session_id: str, message: str, timeout_sec: float) -> SendResult:
        """指定した session_id へメッセージを 1 件送信する。"""
        ...


class SubprocessMuseSender:
    """`/usr/local/bin/musegadget send-user-msg` を呼び出す実装。"""

    def __init__(self, binary_path: str, socket_path: str) -> None:
        self.binary_path = binary_path
        self.socket_path = socket_path

    def is_socket_available(self) -> bool:
        """UNIX ドメインソケットの存在・種別・読み書き権限を確認する。"""
        sock = Path(self.socket_path)
        try:
            st = sock.stat()
        except OSError:
            return False
        if not stat.S_ISSOCK(st.st_mode):
            return False
        return os.access(sock, os.R_OK | os.W_OK)

    async def send(self, session_id: str, message: str, timeout_sec: float) -> SendResult:
        """
        musegadget CLI を `shell=False` 相当で起動し、stdin 経由で本文を渡して配送する。
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                self.binary_path,
                "send-user-msg",
                "--session-id",
                session_id,
                "-",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            return SendResult(
                status="failed",
                error_summary=f"Failed to spawn musegadget: {exc}",
            )

        try:
            _, stderr_bytes = await asyncio.wait_for(
                proc.communicate(message.encode("utf-8")),
                timeout=timeout_sec,
            )
        except TimeoutError:
            # 【Why】musegadget 側が既にリクエストを送出した後にハングしている可能性があるため、
            # プロセスを終了させつつ再送は行わず `unknown` として記録する。
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            return SendResult(
                status="unknown",
                error_summary=f"musegadget timed out after {timeout_sec}s",
            )
        except asyncio.CancelledError:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            raise

        if proc.returncode == 0:
            return SendResult(status="sent")

        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        summary = f"musegadget exited with code {proc.returncode}"
        if stderr_text:
            summary = f"{summary}: {stderr_text[:300]}"
        return SendResult(status="failed", error_summary=summary)

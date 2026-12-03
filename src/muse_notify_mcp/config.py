"""
設定読み込み・宛先解決・セッションIDマスキングモジュール。

[アーキテクチャ要約]
環境変数（および .env）からブリッジの動作パラメータを読み込み、
`target` / `session_id` / `event_type` / デフォルト設定から最終的な送信先
Muse サイドチャット（session_id）を一貫した優先順位で解決する。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# 【Why】外部入力の session_id をそのままサブプロセス引数へ渡すため、
# UUID や英数字・ハイフン・アンダースコアのみを許可し、シェルメタ文字や空白を厳格に排除する。
SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def validate_session_id(value: str) -> str:
    """送信先 session_id の書式を検証して正規化した値を返す。"""
    cleaned = value.strip()
    if not SESSION_ID_PATTERN.match(cleaned):
        raise ValueError("Invalid session_id format (allowed: A-Za-z0-9_-, length 1..128)")
    return cleaned


def mask_session_id(session_id: str) -> str:
    """診断レスポンスや list_targets 向けに session_id をマスク表示する。"""
    if len(session_id) <= 8:
        return "****"
    return f"{session_id[:4]}...{session_id[-4:]}"


@dataclass(frozen=True)
class Settings:
    """muse-notify-mcp の実行時設定。"""

    hook_token: str
    default_session_id: str
    route_map: dict[str, str] = field(default_factory=dict)
    bind_host: str = "0.0.0.0"
    bind_port: int = 8787
    min_interval_sec: float = 20.0
    send_timeout_sec: float = 100.0
    max_hourly_sends: int = 30
    retention_days: int = 7
    db_path: Path = Path("/opt/muse-bridge/data/muse_bridge.db")
    musegadget_bin: str = "/usr/local/bin/musegadget"
    musegadget_sock: str = "/run/musegadget/musegadget.sock"

    def resolve_destination(
        self,
        *,
        target: str | None = None,
        session_id: str | None = None,
        event_type: str | None = None,
    ) -> tuple[str, str]:
        """
        宛先解決優先順位に基づき (session_id, resolved_target_label) を返す。

        優先順位:
          1. 生の session_id 明示指定 -> ("<id>", "direct")
          2. 論理 target 指定 -> route_map から解決（未登録なら即エラー）
          3. event_type フォールバック -> route_map に一致キーがある場合のみ採用
          4. default_session_id -> ("<default>", "default")
        """
        if session_id is not None and session_id.strip():
            return validate_session_id(session_id), "direct"

        if target is not None and target.strip():
            key = target.strip()
            mapped = self.route_map.get(key)
            if not mapped:
                # 【Why】未知の target 名を黙って default に流すと別チャットへの誤送信を招くため明示拒否する。
                raise ValueError(f"Unknown target alias: {key}")
            return validate_session_id(mapped), key

        if event_type is not None and event_type.strip():
            ev_key = event_type.strip()
            mapped = self.route_map.get(ev_key)
            if mapped:
                return validate_session_id(mapped), ev_key

        if self.default_session_id:
            return validate_session_id(self.default_session_id), "default"

        raise ValueError("No destination session_id could be resolved")


def _parse_route_map(raw: str | None) -> dict[str, str]:
    """MUSE_ROUTE_MAP 環境変数の JSON 文字列を検証付きで辞書へ変換する。"""
    if not raw or not raw.strip():
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("MUSE_ROUTE_MAP must be a JSON object")
    result: dict[str, str] = {}
    for k, v in parsed.items():
        if not isinstance(k, str) or not isinstance(v, str) or not k.strip():
            raise ValueError("MUSE_ROUTE_MAP entries must map non-empty string keys to string session_ids")
        result[k.strip()] = validate_session_id(v)
    return result


def load_settings(env_file: str | Path | None = None) -> Settings:
    """環境変数（および任意で .env ファイル）から Settings を構築する。"""
    if env_file is not None:
        load_dotenv(env_file, override=False)
    else:
        load_dotenv(override=False)

    hook_token = os.environ.get("HOOK_TOKEN", "").strip()
    if not hook_token:
        raise ValueError("HOOK_TOKEN environment variable is required")

    route_map = _parse_route_map(os.environ.get("MUSE_ROUTE_MAP"))
    raw_default = os.environ.get("MUSE_DEFAULT_SESSION_ID", "").strip()
    if raw_default:
        default_session_id = validate_session_id(raw_default)
        route_map.setdefault("default", default_session_id)
    elif "default" in route_map:
        default_session_id = route_map["default"]
    else:
        raise ValueError("MUSE_DEFAULT_SESSION_ID (or MUSE_ROUTE_MAP['default']) is required")

    return Settings(
        hook_token=hook_token,
        default_session_id=default_session_id,
        route_map=route_map,
        bind_host=os.environ.get("BIND_HOST", "0.0.0.0").strip() or "0.0.0.0",
        bind_port=int(os.environ.get("BIND_PORT", "8787")),
        min_interval_sec=float(os.environ.get("MIN_INTERVAL_SEC", "20")),
        send_timeout_sec=float(os.environ.get("SEND_TIMEOUT_SEC", "100")),
        max_hourly_sends=int(os.environ.get("MAX_HOURLY_SENDS", "30")),
        retention_days=int(os.environ.get("RETENTION_DAYS", "7")),
        db_path=Path(os.environ.get("DB_PATH", "/opt/muse-bridge/data/muse_bridge.db")),
        musegadget_bin=os.environ.get("MUSEGADGET_BIN", "/usr/local/bin/musegadget").strip(),
        musegadget_sock=os.environ.get("MUSEGADGET_SOCK", "/run/musegadget/musegadget.sock").strip(),
    )

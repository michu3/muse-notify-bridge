#!/usr/bin/env bash
# ==============================================================================
# Linux / WSL2 (Ubuntu 等) 向け muse-notify-mcp 冪等セットアップスクリプト
# ==============================================================================
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/muse-bridge}"
BRIDGE_USER="${BRIDGE_USER:-${SUDO_USER:-$USER}}"
BRIDGE_GROUP="${BRIDGE_GROUP:-$(id -gn "${BRIDGE_USER}")}"
PYTHON_VERSION="${PYTHON_VERSION:-3.12}"

VENV_DIR="${APP_DIR}/venv"
DATA_DIR="${APP_DIR}/data"
ENV_FILE="${APP_DIR}/.env"
SERVICE_SRC="${APP_DIR}/deploy/muse-bridge.service"
SERVICE_DST="/etc/systemd/system/muse-bridge.service"

UV_BIN="${UV_BIN:-}"
if [ -z "${UV_BIN}" ]; then
  if command -v uv >/dev/null 2>&1; then
    UV_BIN="$(command -v uv)"
  elif [ -x "${HOME}/.local/bin/uv" ]; then
    UV_BIN="${HOME}/.local/bin/uv"
  else
    echo "Error: uv binary not found. Install uv or set UV_BIN." >&2
    exit 1
  fi
fi

echo "[1/5] 配置ディレクトリ・権限確認: ${APP_DIR} (${BRIDGE_USER}:${BRIDGE_GROUP})"
sudo mkdir -p "${APP_DIR}" "${DATA_DIR}"
sudo chown -R "${BRIDGE_USER}:${BRIDGE_GROUP}" "${APP_DIR}"
chmod 700 "${DATA_DIR}"

echo "[2/5] Python ${PYTHON_VERSION} 仮想環境の構築とパッケージ導入: ${VENV_DIR}"
"${UV_BIN}" venv "${VENV_DIR}" --python "${PYTHON_VERSION}" --clear
"${UV_BIN}" pip install --python "${VENV_DIR}/bin/python" "${APP_DIR}"

echo "[3/5] .env 初期生成（既存ファイルがある場合は上書きしない）"
if [ ! -f "${ENV_FILE}" ]; then
  GEN_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  GEN_SESSION="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  sed \
    -e "s/^HOOK_TOKEN=.*/HOOK_TOKEN=${GEN_TOKEN}/" \
    -e "s/^MUSE_DEFAULT_SESSION_ID=.*/MUSE_DEFAULT_SESSION_ID=${GEN_SESSION}/" \
    -e "s|^MUSE_ROUTE_MAP=.*|MUSE_ROUTE_MAP={\"default\":\"${GEN_SESSION}\"}|" \
    "${APP_DIR}/.env.example" > "${ENV_FILE}"
  echo "  -> 新規 .env を生成しました（MUSE_DEFAULT_SESSION_ID は仮 UUID のため必要に応じて実サイドチャット ID へ更新してください）"
else
  echo "  -> 既存の ${ENV_FILE} を維持します"
fi
chmod 600 "${ENV_FILE}"

echo "[4/5] systemd サービス配置と再読み込み"
TMP_UNIT="$(mktemp)"
trap 'rm -f "${TMP_UNIT}"' EXIT
sed \
  -e "s|__BRIDGE_USER__|${BRIDGE_USER}|g" \
  -e "s|__BRIDGE_GROUP__|${BRIDGE_GROUP}|g" \
  -e "s|__APP_DIR__|${APP_DIR}|g" \
  "${SERVICE_SRC}" > "${TMP_UNIT}"
sudo cp "${TMP_UNIT}" "${SERVICE_DST}"
sudo chmod 644 "${SERVICE_DST}"
sudo systemctl daemon-reload
sudo systemctl enable --now muse-bridge
sudo systemctl restart muse-bridge

echo "[5/5] サービス稼働状態確認"
sudo systemctl is-active muse-bridge
echo "Setup completed successfully."

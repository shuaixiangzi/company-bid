#!/usr/bin/env bash
set -euo pipefail

# Bootstrap /home/docker/app/bid-2 directory tree and generate secrets template on Rocky Linux.
DATA_ROOT="${1:-/home/docker/app/bid-2}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== 初始化宿主机数据目录: ${DATA_ROOT} ==="
mkdir -p \
  "${DATA_ROOT}/pgdata" \
  "${DATA_ROOT}/store" \
  "${DATA_ROOT}/models" \
  "${DATA_ROOT}/import" \
  "${DATA_ROOT}/secrets" \
  "${DATA_ROOT}/seed" \
  "${DATA_ROOT}/backups"

chmod 700 "${DATA_ROOT}/secrets"

if [ -d "${SCRIPT_DIR}/models/bge-small-zh-v1.5" ] && [ ! -f "${DATA_ROOT}/models/bge-small-zh-v1.5/model.onnx" ]; then
  mkdir -p "${DATA_ROOT}/models"
  cp -a "${SCRIPT_DIR}/models/bge-small-zh-v1.5" "${DATA_ROOT}/models/"
  echo "[OK] 已自动复制本地向量模型到 ${DATA_ROOT}/models/bge-small-zh-v1.5"
fi

if [ -f "${SCRIPT_DIR}/seed/tenderparse.db" ] && [ ! -f "${DATA_ROOT}/seed/tenderparse.db" ]; then
  cp -a "${SCRIPT_DIR}/seed/tenderparse.db" "${DATA_ROOT}/seed/tenderparse.db"
  echo "[OK] 已自动复制旧版账号库到 ${DATA_ROOT}/seed/tenderparse.db（首次启动将自动同步 6 个账号）"
fi
if [ -f "${DATA_ROOT}/seed/tenderparse.db" ]; then
  chmod 600 "${DATA_ROOT}/seed/tenderparse.db"
fi

if [ ! -f "${SCRIPT_DIR}/.env" ]; then
  cp "${SCRIPT_DIR}/.env.example" "${SCRIPT_DIR}/.env"
  DB_PASS="$(openssl rand -hex 20)"
  SESS_SECRET="$(openssl rand -hex 32)"
  WPS_TOKEN="$(openssl rand -hex 24)"
  sed -i "s|^DATA_ROOT=.*|DATA_ROOT=${DATA_ROOT}|" "${SCRIPT_DIR}/.env"
  sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=${DB_PASS}|" "${SCRIPT_DIR}/.env"
  sed -i "s|^COMPANY_BID_M2_SESSION_SECRET=.*|COMPANY_BID_M2_SESSION_SECRET=${SESS_SECRET}|" "${SCRIPT_DIR}/.env"
  sed -i "s|^COMPANY_BID_WPS_REMOTE_TOKEN=.*|COMPANY_BID_WPS_REMOTE_TOKEN=${WPS_TOKEN}|" "${SCRIPT_DIR}/.env"
  chmod 600 "${SCRIPT_DIR}/.env"
  echo "[OK] 已生成 ${SCRIPT_DIR}/.env（含自动随机生成的 DB 密码、会话密钥与 WPS Token）"
  echo "     请将其中 COMPANY_BID_WPS_REMOTE_TOKEN 复制到 Windows WPS 节点的 .env 中！"
else
  echo "[SKIP] ${SCRIPT_DIR}/.env 已存在，保留现有配置。"
fi

echo ""
echo "下一步检查清单："
echo "  1. 将 DeepSeek API Key 写入 ${DATA_ROOT}/secrets/deepseek.key（chmod 600，仅一行纯密钥；默认同时供大模型与 DeepSeek 付费 OCR 使用）"
echo "  2. 如启用百炼混合检索，将百炼 API Key 写入 ${DATA_ROOT}/secrets/dashscope.key（chmod 600）"
echo "  3. 确认离线包中的 bge-small-zh-v1.5 目录位于 ${DATA_ROOT}/models/bge-small-zh-v1.5/"
echo "  4. 如需同步旧版 6 个账号，确认 tenderparse.db 位于 ${DATA_ROOT}/seed/tenderparse.db"
echo "  5. 核对 ${SCRIPT_DIR}/.env 中的 COMPANY_BID_WPS_REMOTE_URL（默认 http://192.168.1.91:18766），并将自动生成的 COMPANY_BID_WPS_REMOTE_TOKEN 复制到 Windows（192.168.1.91）wps-node/.env 的 WPS_NODE_TOKEN"

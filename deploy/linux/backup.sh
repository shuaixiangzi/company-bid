#!/usr/bin/env bash
set -euo pipefail

# Consistent Linux backup: stops API/Workers, checks zero running jobs, dumps PostgreSQL + store + SHA-256 manifests.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${SCRIPT_DIR}"

if [ ! -f .env ]; then
  echo "ERROR: .env not found in ${SCRIPT_DIR}" >&2
  exit 1
fi
set -a
# shellcheck source=/dev/null
source .env
set +a

DATA_ROOT="${DATA_ROOT:-/home/docker/app/bid-2}"
BACKUP_BASE="${DATA_ROOT}/backups"
STAMP="$(date +%Y%m%d-%H%M%S)"
OUT_DIR="${BACKUP_BASE}/${STAMP}"

echo "=== [1/5] 停止 API 与 Worker（PostgreSQL 保持运行）==="
docker compose stop api worker-generation worker-ingest

cleanup() {
  echo "=== [收尾] 恢复启动 API 与 Worker ==="
  docker compose start api worker-generation worker-ingest || true
}
trap cleanup EXIT

echo "=== [2/5] 核对运行队列已静止 ==="
ACTIVE="$(docker compose exec -T postgres psql -XAt -U "${POSTGRES_USER:-company_bid}" -d "${POSTGRES_DB:-company_bid_prod}" \
  -c "SELECT (SELECT count(*) FROM company_bid_platform.jobs WHERE status='running') + (SELECT count(*) FROM company_bid_platform.material_ingest_jobs WHERE status='running')")"
if [ "${ACTIVE}" != "0" ]; then
  echo "ERROR: 仍有 ${ACTIVE} 个运行中的任务，中止备份。" >&2
  exit 1
fi

mkdir -p "${OUT_DIR}"
echo "=== [3/5] 导出 PostgreSQL 逻辑备份 ==="
docker compose exec -T postgres pg_dump -U "${POSTGRES_USER:-company_bid}" --format=custom "${POSTGRES_DB:-company_bid_prod}" > "${OUT_DIR}/platform.dump"
docker compose exec -T postgres pg_restore --list < "${OUT_DIR}/platform.dump" > "${OUT_DIR}/platform.toc"
sha256sum "${OUT_DIR}/platform.dump" | awk '{print $1}' > "${OUT_DIR}/platform.sha256.txt"

echo "=== [4/5] 拷贝受控文件根并校验 SHA-256 ==="
cp -a "${DATA_ROOT}/store" "${OUT_DIR}/store"
(cd "${DATA_ROOT}/store" && find . -type f -print0 | sort -z | xargs -0 -r sha256sum) > "${OUT_DIR}/source.sha256.txt"
(cd "${OUT_DIR}/store" && find . -type f -print0 | sort -z | xargs -0 -r sha256sum) > "${OUT_DIR}/store.sha256.txt"
if ! diff -u "${OUT_DIR}/source.sha256.txt" "${OUT_DIR}/store.sha256.txt"; then
  echo "ERROR: 文件备份哈希校验不一致！" >&2
  exit 1
fi
rm -f "${OUT_DIR}/source.sha256.txt"

echo "=== [5/5] 备份完成 ==="
echo "备份目录: ${OUT_DIR}"
echo "提示: 密钥文件（${DATA_ROOT}/secrets）与 .env 请按公司安全策略单独离线保管。"

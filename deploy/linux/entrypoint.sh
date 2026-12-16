#!/usr/bin/env bash
set -euo pipefail

# Build COMPANY_BID_M2_DSN from POSTGRES_* if not explicitly set
if [ -z "${COMPANY_BID_M2_DSN:-}" ]; then
  PG_USER="${POSTGRES_USER:-company_bid}"
  PG_PASSWORD="${POSTGRES_PASSWORD:-}"
  PG_HOST="${POSTGRES_HOST:-postgres}"
  PG_PORT="${POSTGRES_PORT:-5432}"
  PG_DB="${POSTGRES_DB:-company_bid_prod}"
  if [ -z "${PG_PASSWORD}" ]; then
    echo "ERROR: POSTGRES_PASSWORD or COMPANY_BID_M2_DSN must be set." >&2
    exit 1
  fi
  # URL-encode password safely via Python so special chars never break DSN
  PG_PASS_ENC="$(python -c 'import os, urllib.parse; print(urllib.parse.quote(os.environ["POSTGRES_PASSWORD"], safe=""))')"
  export COMPANY_BID_M2_DSN="postgresql://${PG_USER}:${PG_PASS_ENC}@${PG_HOST}:${PG_PORT}/${PG_DB}"
fi

export COMPANY_BID_M2_ROOT="${COMPANY_BID_M2_ROOT:-/data/store}"
mkdir -p "${COMPANY_BID_M2_ROOT}/staging"

# Wire secret key files automatically when present under /run/company-bid-secrets
if [ -z "${COMPANY_BID_SEMI_FINISHED_KEY_FILE:-}" ] && [ -f /run/company-bid-secrets/deepseek.key ]; then
  export COMPANY_BID_SEMI_FINISHED_KEY_FILE=/run/company-bid-secrets/deepseek.key
fi
if [ -z "${COMPANY_BID_DASHSCOPE_KEY_FILE:-}" ] && [ -f /run/company-bid-secrets/dashscope.key ]; then
  export COMPANY_BID_DASHSCOPE_KEY_FILE=/run/company-bid-secrets/dashscope.key
fi

MODE="${1:-api}"
shift || true

case "${MODE}" in
  migrate)
    echo "[entrypoint] Waiting for PostgreSQL TCP readiness..."
    python -c '
import os, time, psycopg
dsn = os.environ["COMPANY_BID_M2_DSN"]
for attempt in range(1, 31):
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        break
    except Exception as exc:
        if attempt == 30:
            raise
        time.sleep(1)
'
    echo "[entrypoint] Running database migrations..."
    python -m company_bid.platform.admin migrate

    LEGACY_DB="${COMPANY_BID_LEGACY_USERS_DB:-/data/seed/tenderparse.db}"
    if [ -f "${LEGACY_DB}" ]; then
      echo "[entrypoint] Syncing legacy users from ${LEGACY_DB} (idempotent)..."
      SYNC_ARGS=("${LEGACY_DB}")
      if [ -n "${COMPANY_BID_LEGACY_PBKDF2_ITERATIONS:-}" ]; then
        SYNC_ARGS+=(--pbkdf2-iterations "${COMPANY_BID_LEGACY_PBKDF2_ITERATIONS}")
      else
        SYNC_ARGS+=(--pbkdf2-iterations "120000")
      fi
      if [ "${COMPANY_BID_LEGACY_UPDATE_HASH:-0}" = "1" ]; then
        SYNC_ARGS+=(--update-existing-hash)
      fi
      python -m company_bid.platform.admin sync-legacy-users "${SYNC_ARGS[@]}"
    fi

    if [ -n "${COMPANY_BID_INIT_ADMIN_USERNAME:-}" ] && [ -n "${COMPANY_BID_INIT_ADMIN_PASSWORD:-}" ]; then
      echo "[entrypoint] Ensuring bootstrap admin account '${COMPANY_BID_INIT_ADMIN_USERNAME}'..."
      python -m company_bid.platform.admin create-user "${COMPANY_BID_INIT_ADMIN_USERNAME}" \
        --role superadmin \
        --display-name "${COMPANY_BID_INIT_ADMIN_DISPLAY_NAME:-系统管理员}" \
        --password-env COMPANY_BID_INIT_ADMIN_PASSWORD \
        || echo "[entrypoint] Bootstrap admin already exists (skipped)."
    fi
    echo "[entrypoint] Migration & user bootstrap complete."
    ;;

  api)
    SERVE_ARGS=(serve --host 0.0.0.0 --port "${API_INTERNAL_PORT:-8000}")
    if [ "${COMPANY_BID_SECURE_COOKIES:-0}" != "1" ]; then
      SERVE_ARGS+=(--plaintext-http --allow-lan-http)
    fi
    echo "[entrypoint] Starting API server (${SERVE_ARGS[*]})..."
    exec python -m company_bid.platform.admin "${SERVE_ARGS[@]}" "$@"
    ;;

  worker-generation)
    echo "[entrypoint] Starting Generation Worker..."
    exec python -m company_bid.platform.worker --role generation "$@"
    ;;

  worker-ingest)
    echo "[entrypoint] Starting Ingest Worker..."
    exec python -m company_bid.platform.worker --role ingest "$@"
    ;;

  *)
    exec "${MODE}" "$@"
    ;;
esac

# ---------------------------------------------------------------------------
# Stage 1: Build Vue 3 frontend bundle -> /frontend/dist
# ---------------------------------------------------------------------------
FROM node:24-bookworm-slim AS frontend-builder

ARG NPM_REGISTRY=https://registry.npmmirror.com
WORKDIR /frontend

COPY frontend/package.json frontend/package-lock.json ./
RUN npm config set registry "${NPM_REGISTRY}" \
    && npm ci --no-audit --no-fund

COPY frontend/ ./
RUN npm run build


# ---------------------------------------------------------------------------
# Stage 2: Install pinned @deepseek-ai/dsh@0.2.2-rc.5 runtime on Linux amd64
# ---------------------------------------------------------------------------
FROM node:24-bookworm-slim AS dsh-builder

ARG NPM_REGISTRY=https://registry.npmmirror.com
WORKDIR /opt/dsh-app

RUN printf '{"name":"company-bid-dsh","private":true,"dependencies":{"@deepseek-ai/dsh":"0.2.2-rc.5"}}\n' > package.json \
    && npm config set registry "${NPM_REGISTRY}" \
    && npm install --omit=dev --no-audit --no-fund \
    && node -e "const p=require('./node_modules/@deepseek-ai/dsh/package.json'); if (p.name !== '@deepseek-ai/dsh' || p.version !== '0.2.2-rc.5') { console.error('Unexpected dsh version:', p); process.exit(1); }" \
    && test -f /opt/dsh-app/node_modules/@deepseek-ai/dsh/lib/bin.js


# ---------------------------------------------------------------------------
# Stage 3: Final lean Linux runtime (Python 3.12 + Node 24 + DSH + Vue dist)
# ---------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS runtime

ARG APT_MIRROR=
ARG PIP_INDEX_URL=https://pypi.org/simple/
ARG UV_DEFAULT_INDEX=https://pypi.org/simple/
ARG SOURCE_REVISION=
ARG BUILD_TIME=

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=Asia/Shanghai \
    PYTHONUTF8=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:/usr/local/bin:/usr/bin:/bin" \
    COMPANY_BID_M4_WEB_DIST="/app/frontend/dist" \
    COMPANY_BID_SEMI_FINISHED_NODE="/usr/local/bin/node" \
    COMPANY_BID_SEMI_FINISHED_DSH_CLI="/opt/dsh-app/node_modules/@deepseek-ai/dsh/lib/bin.js" \
    COMPANY_BID_EMBEDDING_MODEL_DIR="/data/models/bge-small-zh-v1.5"

# Minimal OS libs: ONNX Runtime (libgomp1), Node 24 (libatomic1), CJK PDF fallback font, curl healthcheck
RUN if [ -n "${APT_MIRROR}" ] && [ -f /etc/apt/sources.list.d/debian.sources ]; then \
        sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get -o Acquire::Retries=5 update \
    && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
        ca-certificates \
        curl \
        fonts-wqy-zenhei \
        libatomic1 \
        libgomp1 \
        tzdata \
    && ln -snf /usr/share/zoneinfo/${TZ} /etc/localtime \
    && echo "${TZ}" > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

# Copy Node 24 runtime and pinned @deepseek-ai/dsh
COPY --from=dsh-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=dsh-builder /opt/dsh-app /opt/dsh-app

# Install uv and sync locked Python dependencies (platform + semantic extras)
WORKDIR /app
RUN pip install --no-cache-dir -i "${PIP_INDEX_URL}" uv

COPY pyproject.toml uv.lock ./
COPY src/ ./src/
COPY experiments/deepseek_harness/ ./experiments/deepseek_harness/

RUN UV_DEFAULT_INDEX="${UV_DEFAULT_INDEX}" \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    uv sync --frozen --no-dev --extra platform --extra semantic \
    && rm -rf /root/.cache/uv /root/.cache/pip

# Copy built Vue SPA and entrypoint script (normalize Windows CRLF -> LF)
COPY --from=frontend-builder /frontend/dist /app/frontend/dist
COPY deploy/linux/entrypoint.sh /app/entrypoint.sh
RUN sed -i 's/\r$//' /app/entrypoint.sh && chmod +x /app/entrypoint.sh \
    && python -c "import json, pathlib; from company_bid.version import APP_VERSION; pathlib.Path('/app/build-meta.json').write_text(json.dumps({'version': APP_VERSION, 'revision': '''${SOURCE_REVISION}'''.strip()[:7], 'built_at': '''${BUILD_TIME}'''.strip()}, ensure_ascii=False) + '\n', encoding='utf-8')"

# Build-time verification of Node 24.9+, DSH SDK 0.2.2-rc.5, Python imports, and frontend dist
RUN node --version \
    && python -c "import company_bid.platform.api, company_bid.platform.worker, company_bid.platform.admin, deepseek_harness.preview, onnxruntime, pypdfium2, psycopg; from company_bid.platform.semi_finished_runner import sdk_configuration; print('SDK verified:', sdk_configuration()['version'])" \
    && test -f /app/frontend/dist/index.html

EXPOSE 8000
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["api"]

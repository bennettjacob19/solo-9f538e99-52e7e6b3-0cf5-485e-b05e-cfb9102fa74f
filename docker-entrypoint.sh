#!/usr/bin/env bash
# 容器入口：先幂等播种两个内置服务的样例，再启动 gunicorn。
set -euo pipefail

cd /app

if [ "${SEED_SAMPLES:-1}" != "0" ]; then
  echo "[entrypoint] 播种内置服务样例转储（如已存在则跳过）..."
  python -m app.seed
fi

echo "[entrypoint] 启动归档服务: ${*}"
exec "$@"

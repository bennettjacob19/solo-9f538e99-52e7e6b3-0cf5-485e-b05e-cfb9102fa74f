#!/usr/bin/env bash
# 完工前核对：
#   1) pytest 全量集成测试（Flask test client + 临时目录 + 小额度）
#   2) 用 gunicorn 起真实服务（256MiB 额度 + 播种），跑 core / seedcheck 演练
#   3) 用 100KB 小额度起第二个服务，跑 quota 优先级/中途退回演练
#   4) 校验 docker-compose.yml 可被 YAML 解析（本机无 Docker 时仅此校验）
#
# 用法： bash scripts/verify.sh [PYTHON]
#   PYTHON 可指定带 flask/pytest/gunicorn 的解释器；默认 python3
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PY="${1:-${PYTHON:-python3}}"
run_e2e() { "$PY" scripts/e2e_check.py "$@"; }
WORK="$(mktemp -d /tmp/archive-verify-XXXXXX)"
CORE_PORT=8011
QUOTA_PORT=8012
CORE_BASE="http://127.0.0.1:${CORE_PORT}"
QUOTA_BASE="http://127.0.0.1:${QUOTA_PORT}"
CORE_LOG="$WORK/core-gunicorn.log"
QUOTA_LOG="$WORK/quota-gunicorn.log"
CORE_PID=""
QUOTA_PID=""
SPARSE_PID=""

cleanup() {
  [ -n "$CORE_PID" ] && kill "$CORE_PID" 2>/dev/null || true
  [ -n "$QUOTA_PID" ] && kill "$QUOTA_PID" 2>/dev/null || true
  [ -n "$SPARSE_PID" ] && kill "$SPARSE_PID" 2>/dev/null || true
  wait 2>/dev/null || true
}
trap cleanup EXIT

echo "############################################################"
echo "# 0. 解释器与依赖: $($PY --version 2>&1) ($PY)"
"$PY" -c "import flask, pytest" 2>/dev/null || {
  echo "缺少 flask/pytest：请先安装 requirements-dev.txt，或传入带依赖的 Python 路径"
  exit 2
}
HAS_GUNICORN=0
"$PY" -m gunicorn --version >/dev/null 2>&1 && HAS_GUNICORN=1
echo "############################################################"
echo "# 1. pytest 集成测试"
echo "############################################################"
"$PY" -m pytest tests/ -q
PYTEST_RC=$?
if [ "$PYTEST_RC" -ne 0 ]; then
  echo "pytest 失败（rc=$PYTEST_RC），终止后续演练"
  exit "$PYTEST_RC"
fi

echo
echo "############################################################"
echo "# 2. 播种内置两个服务样例 -> 启动核心服务 :$CORE_PORT"
echo "############################################################"
mkdir -p "$WORK/core-data"
DATA_DIR="$WORK/core-data" "$PY" -m app.seed

if [ "$HAS_GUNICORN" -eq 1 ]; then
  DATA_DIR="$WORK/core-data" \
  BODY_QUOTA_BYTES=268435456 \
  UPLOAD_STALE_SECONDS=30 \
  REAPER_INTERVAL_SECONDS=10 \
  "$PY" -m gunicorn -w 1 -k gthread --threads 16 \
    --bind "127.0.0.1:${CORE_PORT}" --access-logfile - --error-logfile "$CORE_LOG" \
    app.wsgi:app &
  CORE_PID=$!
else
  DATA_DIR="$WORK/core-data" \
  BODY_QUOTA_BYTES=268435456 \
  UPLOAD_STALE_SECONDS=30 \
  "$PY" -m app.wsgi >"$CORE_LOG" 2>&1 &
  CORE_PID=$!
fi
run_e2e wait --base "$CORE_BASE" --timeout 40 || { echo "核心服务启动失败，日志:"; tail -50 "$CORE_LOG"; exit 1; }

echo
echo "---------- 2a. 核心场景：同组交错 + 半途断开 ----------"
run_e2e core --base "$CORE_BASE"
CORE_RC=$?

echo
echo "---------- 2b. 内置样例播种校验 ----------"
run_e2e seedcheck --base "$CORE_BASE"
SEED_RC=$?

cleanup
trap - EXIT
CORE_PID="" QUOTA_PID=""

echo
echo "############################################################"
echo "# 3. 小额度服务 :$QUOTA_PORT (BODY_QUOTA_BYTES=100000)"
echo "############################################################"
mkdir -p "$WORK/quota-data"
if [ "$HAS_GUNICORN" -eq 1 ]; then
  DATA_DIR="$WORK/quota-data" \
  BODY_QUOTA_BYTES=100000 \
  UPLOAD_STALE_SECONDS=30 \
  REAPER_INTERVAL_SECONDS=10 \
  SEED_SAMPLES=0 \
  "$PY" -m gunicorn -w 1 -k gthread --threads 16 \
    --bind "127.0.0.1:${QUOTA_PORT}" --access-logfile - --error-logfile "$QUOTA_LOG" \
    app.wsgi:app &
  QUOTA_PID=$!
else
  DATA_DIR="$WORK/quota-data" BODY_QUOTA_BYTES=100000 \
    "$PY" -m app.wsgi >"$QUOTA_LOG" 2>&1 &
  QUOTA_PID=$!
fi
run_e2e wait --base "$QUOTA_BASE" --timeout 40 || { echo "额度服务启动失败，日志:"; tail -50 "$QUOTA_LOG"; exit 1; }

echo
echo "---------- 3a. 跨服务优先级 + 接收途中退回 + 取走恢复 ----------"
run_e2e quota --base "$QUOTA_BASE"
QUOTA_RC=$?

echo
echo "---------- 3b. 稀疏上报：末尾空洞 + 逻辑大小超额度 ----------"
# 独立的空数据小额度服务，避免 3a 留下的 80KB 实存影响稀疏场景算术
SPARSE_PORT=8013
SPARSE_BASE="http://127.0.0.1:${SPARSE_PORT}"
SPARSE_LOG="$WORK/sparse-gunicorn.log"
mkdir -p "$WORK/sparse-data"
if [ "$HAS_GUNICORN" -eq 1 ]; then
  DATA_DIR="$WORK/sparse-data" \
  BODY_QUOTA_BYTES=100000 \
  UPLOAD_STALE_SECONDS=30 \
  REAPER_INTERVAL_SECONDS=10 \
  SEED_SAMPLES=0 \
  "$PY" -m gunicorn -w 1 -k gthread --threads 16 \
    --bind "127.0.0.1:${SPARSE_PORT}" --access-logfile - --error-logfile "$SPARSE_LOG" \
    app.wsgi:app &
  SPARSE_PID=$!
else
  DATA_DIR="$WORK/sparse-data" BODY_QUOTA_BYTES=100000 \
    "$PY" -m app.wsgi >"$SPARSE_LOG" 2>&1 &
  SPARSE_PID=$!
fi
run_e2e wait --base "$SPARSE_BASE" --timeout 40 || { echo "稀疏服务启动失败，日志:"; tail -50 "$SPARSE_LOG"; exit 1; }
run_e2e sparse --base "$SPARSE_BASE"
SPARSE_RC=$?
kill "$SPARSE_PID" 2>/dev/null || true
SPARSE_PID=""

cleanup
trap - EXIT

echo
echo "############################################################"
echo "# 4. Compose 文件静态校验"
echo "############################################################"
"$PY" - <<'PYCHECK'
import sys
try:
    import yaml
except ImportError:
    print("PyYAML 不可用，跳过 compose YAML 解析（requirements-dev 含 PyYAML）")
    sys.exit(0)
for f in ("docker-compose.yml",):
    with open(f, encoding="utf-8") as fh:
        doc = yaml.safe_load(fh)
    env = doc["services"]["archive"]["environment"]
    assert doc["services"]["archive"]["ports"] == ["8000:8000"]
    assert "268435456" in env["BODY_QUOTA_BYTES"]
    assert env["SEED_SAMPLES"] == "${SEED_SAMPLES:-1}"
    print(f"[PASS] {f} YAML 结构与关键配置正确（支持环境覆盖）")
PYCHECK
YAML_RC=$?

echo
echo "############################################################"
echo "# 核对结果汇总"
echo "  pytest        : $([ "$PYTEST_RC" -eq 0 ] && echo PASS || echo FAIL)"
echo "  e2e core      : $([ "$CORE_RC" -eq 0 ] && echo PASS || echo FAIL)"
echo "  e2e sparse    : $([ "$SPARSE_RC" -eq 0 ] && echo PASS || echo FAIL)"
echo "  e2e seedcheck : $([ "$SEED_RC" -eq 0 ] && echo PASS || echo FAIL)"
echo "  e2e quota     : $([ "$QUOTA_RC" -eq 0 ] && echo PASS || echo FAIL)"
echo "  compose yaml  : $([ "$YAML_RC" -eq 0 ] && echo PASS || echo FAIL)"
echo "  临时工作目录  : $WORK"
echo "############################################################"

if [ "$PYTEST_RC" -eq 0 ] && [ "$CORE_RC" -eq 0 ] && [ "$SPARSE_RC" -eq 0 ] \
   && [ "$SEED_RC" -eq 0 ] && [ "$QUOTA_RC" -eq 0 ] && [ "$YAML_RC" -eq 0 ]; then
  echo "ALL CHECKS PASSED"
  exit 0
fi
echo "存在失败项，请查看上方输出与 $WORK 下日志"
exit 1

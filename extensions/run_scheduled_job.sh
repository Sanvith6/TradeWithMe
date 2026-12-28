#!/usr/bin/env bash
set -euo pipefail

export TZ="Asia/Kolkata"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
LOG_DIR="${REPO_ROOT}/logs"
DB_DSN="${DB_DSN:-postgresql://trader:trader_dev_password@localhost:5433/market_intel}"
SYMBOLS="${SKOPAQ_SYMBOLS:-RELIANCE,TCS,INFY,HDFCBANK,ICICIBANK}"

JOB="${1:-}"
case "${JOB}" in
  premarket)
    CMD=("${PYTHON_BIN}" -u "${REPO_ROOT}/extensions/scheduler.py" --job premarket --symbols "${SYMBOLS}")
    ;;
  expire)
    CMD=("${PYTHON_BIN}" -u "${REPO_ROOT}/extensions/approval_cli.py" expire)
    ;;
  postmarket)
    CMD=("${PYTHON_BIN}" -u "${REPO_ROOT}/extensions/scheduler.py" --job postmarket)
    ;;
  *)
    echo "Usage: $0 {premarket|expire|postmarket}" >&2
    exit 2
    ;;
esac

mkdir -p "${LOG_DIR}"
cd "${REPO_ROOT}"

LOCK_FILE="${LOG_DIR}/${JOB}.lock"
LOG_FILE="${LOG_DIR}/${JOB}.log"

timestamp_stream() {
  while IFS= read -r line || [[ -n "${line}" ]]; do
    printf '[%s] %s\n' "$(date --iso-8601=seconds)" "${line}"
  done
}

export DB_DSN
export PYTHONPATH="${REPO_ROOT}"

exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
  printf '[%s] [SKIP] Another %s job holds lock %s\n' "$(date --iso-8601=seconds)" "${JOB}" "${LOCK_FILE}" >> "${LOG_FILE}"
  exit 0
fi

{
  echo "[START] job=${JOB}"
  "${CMD[@]}"
  echo "[END] job=${JOB} status=OK"
} 2>&1 | timestamp_stream >> "${LOG_FILE}"

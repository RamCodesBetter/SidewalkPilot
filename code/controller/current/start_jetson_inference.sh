#!/usr/bin/env bash
# Optional pre-flight launcher for the SidewalkPilot Jetson Orin Nano inference server.
# Runs NVIDIA's jetson-diagnostic (if installed) and SidewalkPilot's read-only
# sidewalkpilot-jetson-readiness check before exec'ing jetson_inference_server.py.
# Never modifies vehicle control code, GPIO, servos, or motors.
#
# Usage (on Jetson Orin Nano):
#   ./start_jetson_inference.sh                      # checks v3.4 readiness, launches --model highest
#   ./start_jetson_inference.sh --model 3.4          # checks & pins v3.4
#   ./start_jetson_inference.sh --check-only         # run pre-flight checks only, do not start server
#   ./start_jetson_inference.sh --skip-nvidia-diag   # skip NVIDIA snapshot.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
READINESS_SCRIPT="${REPO_ROOT}/skills/sidewalkpilot-jetson-readiness/scripts/check_readiness.py"
SERVER_SCRIPT="${SCRIPT_DIR}/rc_car_app/jetson_inference_server.py"

CHECK_ONLY=0
SKIP_NVIDIA_DIAG=0
ALLOW_NOT_READY=0
SERVER_MODEL="highest"
PREFLIGHT_MODEL="${RC_CAR_STEERING_MODEL:-3.4}"
EXTRA_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check-only)
      CHECK_ONLY=1
      shift
      ;;
    --skip-nvidia-diag)
      SKIP_NVIDIA_DIAG=1
      shift
      ;;
    --allow-not-ready)
      ALLOW_NOT_READY=1
      shift
      ;;
    --preflight-model)
      PREFLIGHT_MODEL="$2"
      shift 2
      ;;
    --model)
      SERVER_MODEL="$2"
      if [[ "$2" != "highest" && "$2" != "latest" && "$2" != "newest" && "$2" != "max" && "$2" != */* ]]; then
        PREFLIGHT_MODEL="$2"
      fi
      shift 2
      ;;
    -h|--help)
      sed -n '2,12p' "$0"
      exit 0
      ;;
    *)
      EXTRA_ARGS+=("$1")
      shift
      ;;
  esac
done

PYTHON_BIN="${SIDEWALKPILOT_PYTHON:-}"
if [[ -z "${PYTHON_BIN}" ]]; then
  if [[ -n "${VIRTUAL_ENV:-}" && -x "${VIRTUAL_ENV}/bin/python" ]]; then
    PYTHON_BIN="${VIRTUAL_ENV}/bin/python"
  elif [[ -x "${HOME}/.venv/bin/python" ]]; then
    PYTHON_BIN="${HOME}/.venv/bin/python"
  else
    PYTHON_BIN="$(command -v python3)"
  fi
fi

echo "=== SidewalkPilot Jetson Orin Nano Pre-Flight Check ==="
echo "Repo:            ${REPO_ROOT}"
echo "Python:          ${PYTHON_BIN}"
echo "Preflight model: v${PREFLIGHT_MODEL}"
echo "Server model:    ${SERVER_MODEL}"

if [[ "${SKIP_NVIDIA_DIAG}" -eq 0 ]]; then
  for diag_script in \
    "${HOME}/.codex/skills/jetson-diagnostic/scripts/snapshot.sh" \
    "${HOME}/.claude/skills/jetson-diagnostic/scripts/snapshot.sh" \
    "${HOME}/.agents/skills/jetson-diagnostic/scripts/snapshot.sh" \
    "${HOME}/jetson-device-skills/skills/jetson-diagnostic/scripts/snapshot.sh"; do
    if [[ -f "${diag_script}" ]]; then
      echo ""
      echo "--- NVIDIA jetson-diagnostic snapshot ---"
      bash "${diag_script}" --human --tegra-secs 2 --top-procs 5 || true
      break
    fi
  done
fi

echo ""
echo "--- SidewalkPilot readiness check ---"
READINESS_JSON="$("${PYTHON_BIN}" "${READINESS_SCRIPT}" --repo "${REPO_ROOT}" --model "${PREFLIGHT_MODEL}" --python "${PYTHON_BIN}")"
echo "${READINESS_JSON}" | "${PYTHON_BIN}" -m json.tool

DEPLOYMENT_READY="$(printf '%s' "${READINESS_JSON}" | "${PYTHON_BIN}" -c "import json,sys; d=json.load(sys.stdin); print('1' if d.get('deployment_ready') else '0')")"
IP_PRESENT="$(printf '%s' "${READINESS_JSON}" | "${PYTHON_BIN}" -c "import json,sys; d=json.load(sys.stdin); print('1' if d.get('runtime',{}).get('expected_ip_present') else '0')")"
SERVER_RUNNING="$(printf '%s' "${READINESS_JSON}" | "${PYTHON_BIN}" -c "import json,sys; d=json.load(sys.stdin); print('1' if d.get('runtime',{}).get('server_running') else '0')")"

if [[ "${IP_PRESENT}" != "1" ]]; then
  echo "[warn] Private Ethernet IP 10.42.0.2 is not currently assigned. Check the direct Ethernet link to Raspberry Pi 5." >&2
fi

if [[ "${DEPLOYMENT_READY}" != "1" ]]; then
  echo "[error] Pre-flight check FAILED (deployment_ready=false). Check Jetson host, model file, and ONNX Runtime CUDA provider above." >&2
  if [[ "${ALLOW_NOT_READY}" -ne 1 ]]; then
    exit 1
  fi
  echo "[warn] Continuing because --allow-not-ready was passed." >&2
fi

if [[ "${CHECK_ONLY}" -eq 1 ]]; then
  echo "[ok] Pre-flight check passed (--check-only)."
  exit 0
fi

if [[ "${SERVER_RUNNING}" == "1" ]]; then
  echo "[error] jetson_inference_server.py is already running. Stop the existing server before launching a new one." >&2
  exit 1
fi

echo ""
echo "=== Starting jetson_inference_server.py (--model ${SERVER_MODEL}) ==="
exec "${PYTHON_BIN}" "${SERVER_SCRIPT}" --model "${SERVER_MODEL}" "${EXTRA_ARGS[@]}"

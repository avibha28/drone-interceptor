#!/usr/bin/env bash
# Runs any single pursuit mode or the full 4-mode benchmark against the same 3D crossing target.
# Usage:
#   bash scripts/run_pursuit_benchmark.sh all
#   bash scripts/run_pursuit_benchmark.sh pure_pursuit [--show]
#   bash scripts/run_pursuit_benchmark.sh pn [--show]
#   bash scripts/run_pursuit_benchmark.sh lead_intercept [--show]
#   bash scripts/run_pursuit_benchmark.sh vision_kf_lead [--show]
#   bash scripts/run_pursuit_benchmark.sh vision_kf_pn [--show]
#   bash scripts/run_pursuit_benchmark.sh vision_pn [--show]
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${HOME}/venv-ardupilot/bin/python3"
MODE="${1:-all}"
shift || true
EXTRA_ARGS=("$@")
OUT_ROOT="${PROJECT_DIR}/logs/pursuit_runs"

cd "${PROJECT_DIR}"
mkdir -p "${OUT_ROOT}"

wait_disarmed() {
  "${PY}" -c "
from pymavlink import mavutil
import time
m = mavutil.mavlink_connection('tcp:127.0.0.1:5762')
t0 = time.time()
while time.time() - t0 < 240:
    hb = m.recv_match(type='HEARTBEAT', blocking=True, timeout=2)
    if hb and hb.get_srcComponent() == 1:
        if not bool(hb.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED):
            print('  -> vehicle landed & disarmed', flush=True)
            break
    time.sleep(0.5)
else:
    raise RuntimeError('Timed out waiting for vehicle to land and disarm!')
"
  sleep 2
}

run_mode() {
  local mode="$1"
  local mode_args=()
  case "${mode}" in
    pure_pursuit)
      mode_args=(--mode pure_pursuit)
      ;;
    pn)
      mode_args=(--mode pn --nav-gain 4.0)
      ;;
    lead_intercept)
      mode_args=(--mode lead_intercept)
      ;;
    vision_kf_lead)
      mode_args=(--mode vision_kf_lead --adaptive-zoom)
      ;;
    vision_kf_pn)
      mode_args=(--mode vision_kf_pn --nav-gain 4.0 --adaptive-zoom)
      ;;
    vision_pn)
      mode_args=(--mode vision_pn --nav-gain 4.0)
      ;;
    *)
      echo "Unknown mode: ${mode}" >&2
      echo "Valid modes: all, pure_pursuit, pn, lead_intercept, vision_kf_lead, vision_kf_pn, vision_pn" >&2
      exit 1
      ;;
  esac

  echo "=========================================="
  echo "Running mode: ${mode}"
  echo "=========================================="
  "${PY}" -m interceptor.run_intercept \
    "${mode_args[@]}" \
    --pattern crossing \
    --target-speed 4.5 \
    --target-start -18 35 8 \
    --alt-amp 2.0 \
    --takeoff-alt 8 \
    --chase-speed 9.0 \
    --intercept-radius 2.5 \
    --post-action rtl \
    --timeout 25 \
    --log-dir "${OUT_ROOT}/${mode}" \
    "${EXTRA_ARGS[@]}"
}

if [[ "${MODE}" == "all" ]]; then
  for m in pure_pursuit pn lead_intercept vision_kf_lead; do
    wait_disarmed
    run_mode "${m}"
  done
  "${PY}" -m interceptor.plot_benchmark \
    "pure_pursuit=${OUT_ROOT}/pure_pursuit/telemetry.csv" \
    "pn=${OUT_ROOT}/pn/telemetry.csv" \
    "lead_intercept=${OUT_ROOT}/lead_intercept/telemetry.csv" \
    "vision_kf_lead=${OUT_ROOT}/vision_kf_lead/telemetry.csv" \
    --title "Pursuit Modes Benchmark (3D Crossing 4.5 m/s, ±2 m Wave)" \
    --out "${OUT_ROOT}/benchmark_comparison.png"
else
  run_mode "${MODE}"
fi

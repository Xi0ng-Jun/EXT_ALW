#!/usr/bin/env bash
# End-to-end server pipeline for ALW external optimization baselines (MH-first, then GEPA).
# Starts cleanly from a brand-new empty directory without touching HB_REPO or existing data.
#
# Required env vars:
#   HB_REPO        Path to Xi0ng-Jun/harness-builder checkout at exact commit 23123b4
#   BASELINE_ROOT  Path to existing 12-task Claude v0 practice baselines (hb-alw-base or materials pack)
#
# Optional env vars:
#   WORKDIR                  Writable output/state directory (default: ./work)
#   BASE_SCENARIO            Prepared 23123b4 ALW scenario dir (default: ${HB_REPO}/scenarios/alw)
#   V0_DIR                   Claude v0 harness dir (default: ${BASE_SCENARIO}/harness)
#   BASELINE_CSV             Path to claude-v5-v0-40-tasks-updated.csv (for report & practice12 v0 reuse)
#   BASELINE_METRICS         Directory with first-pass.tsv & claude-v0-practice12/ (auto-detected from CSV)
#   V0_HELDOUT14_STATE       Optional completed Claude v0 heldout14 state dir
#   V0_REMAINING14_STATE     Optional completed Claude v0 remaining14 state dir
#   HOURS                    Wall-clock budget per arm in hours (default: 48)
#   PARALLEL                 Concurrent solver slots (default: 4)
#   SEED                     Random seed for GEPA & eval waves (default: 0)
#   ALLOW_ACTIVE_CONTAINERS  Set to 1 to warn instead of failing on your own active hb.run containers
#
# Usage:
#   scripts/run_server_pipeline.sh {preflight|probe|mh|eval40_mh|mh_full|gepa|eval40_gepa|gepa_full|eval40|report|all}
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EX_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

STAGE="${1:-}"
if [[ -z "${STAGE}" || "${STAGE}" == "-h" || "${STAGE}" == "--help" ]]; then
  sed -n '2,24p' "${BASH_SOURCE[0]}"
  exit 0
fi

: "${HB_REPO:?Set HB_REPO to your harness-builder@23123b4 checkout (e.g. ~/autoalw/harness-builder)}"
: "${BASELINE_ROOT:?Set BASELINE_ROOT to your 12-task Claude v0 baseline root (e.g. \$R/hb-alw-base)}"

WORKDIR="${WORKDIR:-${PWD}/work}"
BASE_SCENARIO="${BASE_SCENARIO:-${HB_REPO}/scenarios/alw}"
V0_DIR="${V0_DIR:-${BASE_SCENARIO}/harness}"
HOURS="${HOURS:-48}"
PARALLEL="${PARALLEL:-4}"
SEED="${SEED:-0}"

export EX_DIR HB_REPO V0_DIR WORKDIR
export PYTHONPATH="${EX_DIR}:${HB_REPO}/src:${EX_DIR}/third_party/gepa/src${PYTHONPATH:+:${PYTHONPATH}}"

mkdir -p "${WORKDIR}/states" "${WORKDIR}/out" "${WORKDIR}/eval_states" "${WORKDIR}/report"

ensure_split_scenarios() {
  python3 -B "${EX_DIR}/scripts/prepare_server_workdir.py" \
    --base-scenario "${BASE_SCENARIO}" \
    --workdir "${WORKDIR}"
}

arm_frozen_is_v0() {
  local winner_json="$1/frozen_winner.json"
  [[ -f "${winner_json}" ]] || return 1
  python3 -B -c 'import json, sys; d = json.load(open(sys.argv[1])); sys.exit(0 if d.get("is_v0") is True else 1)' "${winner_json}"
}

do_preflight() {
  echo "=== [Stage: preflight] ==="
  "${EX_DIR}/scripts/package_for_server.sh" --preflight
  ensure_split_scenarios
  echo "--- Meta-Harness dry-run ---"
  python3 -B "${EX_DIR}/run_meta_harness.py" \
    --scenario "${BASE_SCENARIO}" \
    --state "${WORKDIR}/states/mh-dev" \
    --v0-dir "${V0_DIR}" \
    --baseline-root "${BASELINE_ROOT}" \
    --output-dir "${WORKDIR}/out/mh" \
    --hours "${HOURS}" \
    --parallel "${PARALLEL}" \
    --dry-run
  echo "--- GEPA dry-run ---"
  python3 -B "${EX_DIR}/run_gepa.py" \
    --scenario "${BASE_SCENARIO}" \
    --state "${WORKDIR}/states/gepa-dev" \
    --v0-dir "${V0_DIR}" \
    --baseline-root "${BASELINE_ROOT}" \
    --output-dir "${WORKDIR}/out/gepa" \
    --hours "${HOURS}" \
    --parallel "${PARALLEL}" \
    --seed "${SEED}" \
    --dry-run
}

do_probe() {
  echo "=== [Stage: probe] (1 tiny GEPA reflection request via Gateway) ==="
  python3 -B "${EX_DIR}/run_gepa.py" \
    --scenario "${BASE_SCENARIO}" \
    --state "${WORKDIR}/states/gepa-dev" \
    --v0-dir "${V0_DIR}" \
    --baseline-root "${BASELINE_ROOT}" \
    --output-dir "${WORKDIR}/out/gepa" \
    --hours "${HOURS}" \
    --parallel "${PARALLEL}" \
    --seed "${SEED}" \
    --dry-run \
    --probe-reflection
}

do_mh() {
  echo "=== [Stage: mh] (48h wall-clock cap, 4 slots, practice12) ==="
  python3 -B "${EX_DIR}/run_meta_harness.py" \
    --scenario "${BASE_SCENARIO}" \
    --state "${WORKDIR}/states/mh-dev" \
    --v0-dir "${V0_DIR}" \
    --baseline-root "${BASELINE_ROOT}" \
    --output-dir "${WORKDIR}/out/mh" \
    --hours "${HOURS}" \
    --parallel "${PARALLEL}"
}

do_gepa() {
  echo "=== [Stage: gepa] (48h wall-clock cap, 4 slots, practice12) ==="
  python3 -B "${EX_DIR}/run_gepa.py" \
    --scenario "${BASE_SCENARIO}" \
    --state "${WORKDIR}/states/gepa-dev" \
    --v0-dir "${V0_DIR}" \
    --baseline-root "${BASELINE_ROOT}" \
    --output-dir "${WORKDIR}/out/gepa" \
    --hours "${HOURS}" \
    --parallel "${PARALLEL}" \
    --seed "${SEED}"
}

_run_single_arm_40() {
  local arm_label="$1"
  local arm_out="$2"
  local v0_h14="${3:-}"
  local v0_r14="${4:-}"
  local v0_p12="${5:-}"

  ensure_split_scenarios

  local h14_extra=()
  [[ -n "${v0_h14}" ]] && h14_extra+=(--v0-existing "${v0_h14}")
  python3 -B "${EX_DIR}/scripts/run_40task_eval.py" run \
    --scenario "${WORKDIR}/scenarios/heldout14" \
    --split heldout14 \
    --state-root "${WORKDIR}/eval_states" \
    --arm "${arm_label}=${arm_out}" \
    --parallel "${PARALLEL}" \
    --seed "${SEED}" \
    "${h14_extra[@]}"

  local r14_extra=()
  [[ -n "${v0_r14}" ]] && r14_extra+=(--v0-existing "${v0_r14}")
  python3 -B "${EX_DIR}/scripts/run_40task_eval.py" run \
    --scenario "${WORKDIR}/scenarios/remaining14" \
    --split remaining14 \
    --state-root "${WORKDIR}/eval_states" \
    --arm "${arm_label}=${arm_out}" \
    --parallel "${PARALLEL}" \
    --seed "${SEED}" \
    "${r14_extra[@]}"

  local p12_extra=()
  [[ -n "${v0_p12}" ]] && p12_extra+=(--v0-existing "${v0_p12}")
  python3 -B "${EX_DIR}/scripts/run_40task_eval.py" run \
    --scenario "${WORKDIR}/scenarios/practice12" \
    --split practice12 \
    --state-root "${WORKDIR}/eval_states" \
    --arm "${arm_label}=${arm_out}" \
    --parallel "${PARALLEL}" \
    --seed "${SEED}" \
    "${p12_extra[@]}"
}

do_eval40_mh() {
  echo "=== [Stage: eval40_mh] (MH* 40-task eval: heldout14 -> remaining14 -> independent practice12) ==="
  _run_single_arm_40 "MH*" "${WORKDIR}/out/mh" \
    "${V0_HELDOUT14_STATE:-}" \
    "${V0_REMAINING14_STATE:-}" \
    "${BASELINE_CSV:-}"
}

do_eval40_gepa() {
  echo "=== [Stage: eval40_gepa] (GEPA* 40-task eval: heldout14 -> remaining14 -> independent practice12) ==="
  local v0_h14="${V0_HELDOUT14_STATE:-}"
  local v0_r14="${V0_REMAINING14_STATE:-}"
  if arm_frozen_is_v0 "${WORKDIR}/out/mh"; then
    if [[ -z "${v0_h14}" && -d "${WORKDIR}/eval_states/mh-heldout14" ]]; then
      v0_h14="${WORKDIR}/eval_states/mh-heldout14"
    fi
    if [[ -z "${v0_r14}" && -d "${WORKDIR}/eval_states/mh-remaining14" ]]; then
      v0_r14="${WORKDIR}/eval_states/mh-remaining14"
    fi
  fi
  _run_single_arm_40 "GEPA*" "${WORKDIR}/out/gepa" \
    "${v0_h14}" \
    "${v0_r14}" \
    "${BASELINE_CSV:-}"
}

do_eval40() {
  echo "=== [Stage: eval40] (interleaved MH* + GEPA*: heldout14 -> remaining14 -> independent practice12) ==="
  ensure_split_scenarios

  local h14_extra=()
  [[ -n "${V0_HELDOUT14_STATE:-}" ]] && h14_extra+=(--v0-existing "${V0_HELDOUT14_STATE}")
  python3 -B "${EX_DIR}/scripts/run_40task_eval.py" run \
    --scenario "${WORKDIR}/scenarios/heldout14" \
    --split heldout14 \
    --state-root "${WORKDIR}/eval_states" \
    --arm "MH*=${WORKDIR}/out/mh" \
    --arm "GEPA*=${WORKDIR}/out/gepa" \
    --parallel "${PARALLEL}" \
    --seed "${SEED}" \
    "${h14_extra[@]}"

  local r14_extra=()
  [[ -n "${V0_REMAINING14_STATE:-}" ]] && r14_extra+=(--v0-existing "${V0_REMAINING14_STATE}")
  python3 -B "${EX_DIR}/scripts/run_40task_eval.py" run \
    --scenario "${WORKDIR}/scenarios/remaining14" \
    --split remaining14 \
    --state-root "${WORKDIR}/eval_states" \
    --arm "MH*=${WORKDIR}/out/mh" \
    --arm "GEPA*=${WORKDIR}/out/gepa" \
    --parallel "${PARALLEL}" \
    --seed "${SEED}" \
    "${r14_extra[@]}"

  local p12_extra=()
  [[ -n "${BASELINE_CSV:-}" ]] && p12_extra+=(--v0-existing "${BASELINE_CSV}")
  python3 -B "${EX_DIR}/scripts/run_40task_eval.py" run \
    --scenario "${WORKDIR}/scenarios/practice12" \
    --split practice12 \
    --state-root "${WORKDIR}/eval_states" \
    --arm "MH*=${WORKDIR}/out/mh" \
    --arm "GEPA*=${WORKDIR}/out/gepa" \
    --parallel "${PARALLEL}" \
    --seed "${SEED}" \
    "${p12_extra[@]}"
}

do_report() {
  echo "=== [Stage: report] (40-task paired report + Gateway dev spend) ==="
  local args=()
  local has_mh=0 has_gepa=0

  if [[ -f "${WORKDIR}/out/mh/frozen_winner.json" ]]; then
    args+=(--arm-dev "MH*=${WORKDIR}/out/mh")
    has_mh=1
  fi
  for sp in practice12 heldout14 remaining14; do
    if [[ -d "${WORKDIR}/eval_states/mh-${sp}" ]]; then
      args+=(--arm-split "MH*:${sp}=${WORKDIR}/eval_states/mh-${sp}")
      has_mh=1
    fi
  done

  if [[ -f "${WORKDIR}/out/gepa/frozen_winner.json" ]]; then
    args+=(--arm-dev "GEPA*=${WORKDIR}/out/gepa")
    has_gepa=1
  fi
  for sp in practice12 heldout14 remaining14; do
    if [[ -d "${WORKDIR}/eval_states/gepa-${sp}" ]]; then
      args+=(--arm-split "GEPA*:${sp}=${WORKDIR}/eval_states/gepa-${sp}")
      has_gepa=1
    fi
  done

  if [[ "${has_mh}" -eq 0 && "${has_gepa}" -eq 0 ]]; then
    echo "[FAIL] No MH* or GEPA* outputs found under ${WORKDIR}" >&2
    exit 1
  fi

  [[ -n "${BASELINE_CSV:-}" ]] && args+=(--baseline-csv "${BASELINE_CSV}")
  [[ -n "${BASELINE_METRICS:-}" ]] && args+=(--baseline-metrics-root "${BASELINE_METRICS}")
  [[ -n "${V0_HELDOUT14_STATE:-}" ]] && args+=(--arm-split "Claude v0:heldout14=${V0_HELDOUT14_STATE}")
  [[ -n "${V0_REMAINING14_STATE:-}" ]] && args+=(--arm-split "Claude v0:remaining14=${V0_REMAINING14_STATE}")

  python3 -B "${EX_DIR}/scripts/run_40task_eval.py" report \
    "${args[@]}" \
    --out-dir "${WORKDIR}/report"

  if [[ "${has_mh}" -eq 1 && "${has_gepa}" -eq 0 ]]; then
    mkdir -p "${WORKDIR}/report_mh_only"
    cp -f "${WORKDIR}/report/report.md" "${WORKDIR}/report/paired_scores.csv" "${WORKDIR}/report/report.json" \
      "${WORKDIR}/report_mh_only/"
    echo "Saved MH-only 40-task snapshot to ${WORKDIR}/report_mh_only/"
  fi
}

case "${STAGE}" in
  preflight)   do_preflight ;;
  probe)       do_probe ;;
  mh)          do_mh ;;
  eval40_mh)   do_eval40_mh ;;
  mh_full)
    do_preflight
    do_mh
    do_eval40_mh
    do_report
    ;;
  gepa)        do_gepa ;;
  eval40_gepa) do_eval40_gepa ;;
  gepa_full)
    do_preflight
    do_probe
    do_gepa
    do_eval40_gepa
    do_report
    ;;
  eval40)      do_eval40 ;;
  report)      do_report ;;
  all)
    do_preflight
    do_probe
    do_mh
    do_eval40_mh
    do_report
    do_gepa
    do_eval40_gepa
    do_report
    ;;
  *)
    echo "Unknown stage: ${STAGE} (expected: preflight|probe|mh|eval40_mh|mh_full|gepa|eval40_gepa|gepa_full|eval40|report|all)" >&2
    exit 2
    ;;
esac
